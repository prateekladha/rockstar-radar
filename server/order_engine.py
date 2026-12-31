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

from . import scanners, watchpins, exit_engine, decision_log
from radar.control import user_settings
from .models import EngineLease, Order, User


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
    _ABSORB_MISMATCH.pop(getattr(order, 'id', None), None)   # no exit of this row is pending any more
    _REDRIVE_AT.pop(getattr(order, 'id', None), None)
    decision_log.on_exit(order)        # pure recording; never raises (server/decision_log.py)


def _entry_triggered(order: Order, px: float, through: bool = False) -> bool:
    """LIMIT entry (option B): fill ONLY when the market reaches the entry LEVEL from the correct side,
    at that level — never by chasing a price that has already run past it.

    A LONG (buy-limit) fills when the market is at or BELOW entry; a SHORT (sell-limit) at or ABOVE entry.
    This is what the real market does: you cannot buy below / sell above your limit, and once price has
    blown past the level you simply don't get the stale level — you cannot short at 1924 when the market
    is already 1919. If the level is never reached, the order rests unfilled (a missed entry — the honest
    outcome of a limit you didn't get), rather than chasing CMP.
    `through`: the price must trade THROUGH the level (strictly below a buy limit / above a sell limit) - a print
    exactly at the level does not prove a resting order there was filled (others queue ahead of it)."""
    if through:
        return px < order.entry if order.side == 'LONG' else px > order.entry
    if order.side == 'LONG':
        return px <= order.entry
    return px >= order.entry


def _orb_limit(order: Order) -> bool:
    """An ORB auto entry placed as a LIMIT at its ticket entry (the OR edge: owner decision 2026-12-19)."""
    return getattr(order, 'source', None) == 'auto' and (getattr(order, 'order_type', None) or '') == 'limit'


def _orb_limit_rules(cfg: dict) -> bool:
    """The 2026-12-19 ORB order rules are on (key `orb_entry_limit_at_level`): tickets are limits at the OR edge."""
    return bool((cfg or {}).get('orb_entry_limit_at_level', True))


def _orb_entry_cutoff_on(cfg: dict) -> bool:
    """Unfilled / unconfirmed ORB tickets end at the user's new-trade cutoff (key `orb_limit_expire_at_entry_cutoff`)."""
    return bool((cfg or {}).get('orb_limit_expire_at_entry_cutoff', True))


def _orb_order_type(cfg: dict) -> str:
    """How an ORB auto ticket is sent: a LIMIT at the ticket entry (default; key `orb_entry_limit_at_level`), never
    a market order that chases a price that has left. 'market' only with the key off (the old behaviour)."""
    return 'limit' if bool((cfg or {}).get('orb_entry_limit_at_level', True)) else 'market'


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
      - committed: ₹ margin already blocked on their open and working rows (see committed_margin: every row
        that recorded one, live or paper, auto or placed from the app's form);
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
    committed = committed_margin(db, user)
    blocked_manual: set[str] = set()
    if bool(cfg.get('block_reentry_after_manual_exit', True)):
        today = now_ist().date()
        # only the book the entries will be written to (_place_auto_order's test): a manual exit in practice or in
        # the other mode does not block a real re-entry
        bmode, bsim = _book(user, 'live' if (_is_live(user) and app_id and token) else 'paper')
        for mo in db.query(Order).filter(
                Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')), Order.sim == bsim,
                Order.mode == bmode, Order.status == 'closed', Order.exit_reason == 'manual').all():
            if mo.closed_at and mo.closed_at.replace(tzinfo=_tz.utc).astimezone(IST).date() == today:
                blocked_manual.add(watchpins.bare(mo.symbol))
    # Owner's rule (2026-12-16): never ENTER a stock where the account holds a manual (non-app) intraday
    # position at FYERS - the two would net into one broker position the app cannot manage cleanly.
    blocked_manual |= set(_manual_positions(db, user))
    blocked_manual |= _fyers_held(db, user)          # one book: FYERS-placed positions the platform now manages
    return app_id, token, committed, blocked_manual


_SKIPPED_OLD: dict = {'day': None, 'seen': set()}


def _skip_already_logged(user_id: int, row: dict, day) -> bool:
    return _SKIPPED_OLD['day'] == day and (user_id, row.get('symbol'), row.get('side')) in _SKIPPED_OLD['seen']


def _log_skipped_old(user_id: int, row: dict, fresh_sec: int, price, day) -> bool:
    """One log line per user, stock, side and day when a RETEST_READY is not entered because it is past its
    entry window. The engine re-reads the same signal every few seconds, so without the once-a-day guard
    this would print thousands of lines. Returns True when a line was written.

    The line carries what is needed to judge the window later: how old the signal was when first skipped
    (just over the window = something held the entry back; much older = the signal was first seen late), the
    signal's own entry and stop, and the price at the moment of the skip."""
    if _SKIPPED_OLD['day'] != day:
        _SKIPPED_OLD['day'], _SKIPPED_OLD['seen'] = day, set()
    key = (user_id, row.get('symbol'), row.get('side'))
    if key in _SKIPPED_OLD['seen']:
        return False
    _SKIPPED_OLD['seen'].add(key)
    age = row.get('signal_age_sec') or 0
    entry, stop = row.get('entry'), row.get('stop')
    move = ''
    if price and entry:
        pct = (float(price) - float(entry)) / float(entry) * 100 * (1 if row.get('side') == 'LONG' else -1)
        move = f' ({pct:+.2f}% from the signal entry, in the trade direction)'
    print(f"[order-engine] SKIPPED signal too old: user={user_id} {row.get('symbol')} {row.get('side')} "
          f"RETEST_READY age {int(age)}s (window {int(fresh_sec)}s) | signal entry {entry} stop {stop} "
          f"| price now {price}{move}")
    return True


# ---------------------------------------------------------------------------------------------------
# P3 observability: WHY a signal was or was not auto-traded.
# The entry loops below are a chain of `continue`s; each one that turns a tradeable signal away records a
# short verdict here. Recording never changes what is traded and never raises.
_VERDICTS_SAVED: dict = {}      # (user_id, day, strategy, symbol) -> (side, code, reason) as last written
_VERDICTS_LOADED: dict = {'day': None}


def committed_margin(db: Session, user: User, mode: str | None = None) -> float:
    """Broker margin blocked on the user's open and working rows - EVERY row that recorded one: the auto entries
    and, since 2026-12-18 (owner: "why are we not fixing it?"), manual orders placed from the app's own form. One sum
    for the engine's gate, Confirm, the manual form and the Trades page's capital bar, so the "share of FYERS balance
    usable" cap cannot be passed by placing orders by hand one at a time. Rows without a figure (paper manual orders,
    positions taken over from FYERS) count as 0, as before. `mode`: only rows of that mode."""
    conds = [Order.user_id == user.id, Order.status.in_(('open', 'pending')), Order.margin_used.isnot(None)]
    if mode in ('live', 'paper'):
        conds.append(Order.mode == mode)
    return sum((o.margin_used or 0.0) for o in db.query(Order).filter(*conds).all())


def _verdict(bag, user_id: int, strategy: str, sym: str, side, code: str, reason: str) -> None:
    if bag is not None and sym:
        bag[(user_id, strategy, sym)] = (side or '', code, reason)


def _load_verdicts(db: Session, day: str) -> None:
    """Fill the in-memory record from the table once per process and day, so that after a restart the
    engine still knows what it has already said about each signal."""
    if _VERDICTS_LOADED.get('day') == day:
        return
    from .models import AutoVerdict
    try:
        for k in [k for k in _VERDICTS_SAVED if k[1] != day]:      # yesterday's
            _VERDICTS_SAVED.pop(k, None)
        for v in db.query(AutoVerdict).filter_by(day=day).all():
            _VERDICTS_SAVED[(v.user_id, day, v.strategy, v.symbol)] = (v.side or '', v.code, v.reason)
        _VERDICTS_LOADED['day'] = day
    except Exception as e:
        db.rollback()
        print(f'[order-engine] verdicts not loaded (non-critical): {type(e).__name__}: {e}')


def _save_verdicts(db: Session, day: str, bag: dict) -> int:
    """Write the verdicts whose ANSWER changed since they were last written. Returns how many were written.

    "Changed" means the side or the code - not the wording, which may carry a number that moves with price
    (rewriting it every pass would be a constant trickle of writes all session). And what happened is not
    overwritten by what is true now: once a trade was placed, "already in a position" on the next pass
    would only hide the fact."""
    from .models import AutoVerdict
    try:
        _load_verdicts(db, day)
        changed = {}
        for (uid, strategy, sym), v in bag.items():
            last = _VERDICTS_SAVED.get((uid, day, strategy, sym))
            if last is not None and last[:2] == v[:2]:
                continue
            if last is not None and last[1] in ('placed', 'awaiting') and v[1] in ('in_position', 'pending') \
                    and last[0] == v[0]:
                continue
            changed[(uid, strategy, sym)] = v
        if not changed:
            return 0
        for (uid, strategy, sym), (side, code, reason) in changed.items():
            row = (db.query(AutoVerdict).filter_by(user_id=uid, day=day, strategy=strategy, symbol=sym).first()
                   or AutoVerdict(user_id=uid, day=day, strategy=strategy, symbol=sym))
            row.side, row.code, row.reason, row.updated_at = side, code, reason[:500], datetime.utcnow()
            db.add(row)
        db.commit()
        for (uid, strategy, sym), v in changed.items():
            _VERDICTS_SAVED[(uid, day, strategy, sym)] = v
        return len(changed)
    except Exception as e:
        db.rollback()
        print(f'[order-engine] verdicts not saved (non-critical): {type(e).__name__}: {e}')
        return 0


def _orb_signal_rows(rows: list, trigger: str) -> list:
    """The rows that carry a signal the engine would consider entering."""
    want = ('CONFIRMED', 'RETEST_READY') if trigger == 'CONFIRMED' else ('RETEST_READY',)
    return [r for r in rows if r.get('state') in want and r.get('side') in ('LONG', 'SHORT')]


def _verdict_all(bag, user_id: int, strategy: str, rows: list, code: str, reason: str) -> None:
    """The same verdict for every signal of a user (an account-level reason)."""
    for r in rows:
        _verdict(bag, user_id, strategy, watchpins.bare(r.get('symbol') or ''),
                 r.get('side') or (r.get('trade') or {}).get('side'), code, reason)


def _retest_too_old(row: dict, fresh_sec: int, sim: bool) -> bool:
    """True when a RETEST_READY signal is past its entry window and must not open a NEW position."""
    if sim or row.get('state') != 'RETEST_READY':
        return False
    age = row.get('signal_age_sec')
    return age is not None and age > fresh_sec


def _auto_universe(rows: list, cfg: dict):
    """The stocks ORB may AUTO-trade today: the `orb_auto_top_n` most heavily traded names in the scan
    (ranked by median daily turnover, which is what the scanner's own selection score is built on).
    Returns None when the limit is off (0) or the scan carries no turnover figures.

    Why: over the full-year backtest the engine's results were steadier in the most liquid names - a far
    smaller drawdown for a similar return - because their costs and slippage are lowest. The radar still
    shows every scanned stock; this only limits what the engine enters by itself."""
    n = int(cfg.get('orb_auto_top_n', 0) or 0)
    ranked = sorted(((float(r.get('turnover_cr') or 0), watchpins.bare(r['symbol'])) for r in rows if r.get('symbol')),
                    reverse=True)
    if n <= 0 or not ranked or ranked[0][0] <= 0:
        return None
    # A stock the user pinned to today's watchlist is their own deliberate pick: always allowed.
    pinned = {watchpins.bare(r['symbol']) for r in rows if r.get('symbol') and str(r.get('source') or '').upper() == 'MORNING'}
    return {sym for _, sym in ranked[:n]} | pinned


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
                committed: float, paper_capital: float | None = None, margin_cap: float | None = None,
                broker_avail: bool = False, why: dict | None = None):
    """All pre-placement parity gates for ONE candidate. Returns the ₹ margin to reserve for it
    (0.0 when the margin gate is off), or None to SKIP the entry.
    Gates: liquidity sanity (notional vs daily turnover), margin fundability, and the intraday-leverage
    floor (a ~1x stock gets no real MIS benefit). See docs/PAPER_LIVE_PARITY.md.

    Fundability is checked against `paper_capital` — the user's CONFIGURED paper capital — when given,
    not the real broker balance. Paper trading funds against your settings balance; the live broker
    balance is irrelevant to paper and is often ₹0 for a data/unfunded FYERS login, which would
    (wrongly) block every paper entry. The margin REQUIREMENT and the leverage still come from the real
    FYERS margin API, so sizing stays realistic — a position still can't exceed what the paper capital
    can margin. Falls back to the broker's available balance only when no paper_capital is supplied.

    `why` (optional dict): on a skip, why['code'] names the gate that refused - 'too_large' (turnover),
    'margin_unreadable' (FYERS's margin figure could not be read), 'no_leverage' (below the leverage floor) or
    'margin' (not enough) - so the verdict shown to the user states the real reason. Recording only."""
    def no(code):
        if why is not None:
            why['code'] = code
        return None
    cap_pct = float(cfg.get('fill_max_pct_daily_turnover', 0) or 0)
    if cap_pct > 0 and turnover_cr and (qty * entry / 1e7) > cap_pct / 100.0 * float(turnover_cr):
        return no('too_large')
    if not bool(cfg.get('paper_margin_gate', True)):
        return 0.0
    from . import broker_orders
    try:
        mg = broker_orders.fetch_order_margin(app_id, token, symbol=fy_symbol, qty=qty, side=side)
    except Exception:
        return no('margin_unreadable')
    lev = _intraday_leverage(qty * entry, mg['margin_total'])
    if lev is not None and lev < float(cfg.get('intraday_leverage_floor', 1.0) or 1.0):
        return no('no_leverage')
    if broker_avail:
        # LIVE: the order must also fit what FYERS says is available RIGHT NOW (manual trades in the same account
        # use it too). The margin reply carries it, so this costs no extra call.
        try:
            if float(mg['margin_total']) > float(mg.get('margin_avail') or 0):
                return no('margin')
        except (TypeError, ValueError):
            return no('margin_unreadable')
    avail = float(paper_capital) if paper_capital is not None else mg['margin_avail']
    if margin_cap is not None:   # point 3: cap CUMULATIVE margin blocked at pct% of broker funds (live)
        avail = min(avail, float(margin_cap))
    if not _fundable(mg['margin_total'], avail, committed):
        return no('margin_unreadable' if mg.get('margin_total') is None or avail is None else 'margin')
    return mg['margin_total']


def _gate_refusal(cfg: dict, why: dict) -> tuple:
    """(verdict code, text) for an entry `_gate_entry` refused - the gate that actually refused it."""
    code = (why or {}).get('code') or 'margin'
    if code == 'too_large':
        return code, ('The order is too large for this stock: it would be more than '
                      f"{float(cfg.get('fill_max_pct_daily_turnover', 0) or 0):g}% of its daily turnover.")
    if code == 'margin_unreadable':
        return code, ('The margin FYERS needs for this trade could not be read just now, so it was not placed '
                      '(it is checked again on the next pass).')
    if code == 'no_leverage':
        return code, ('FYERS gives this stock less than '
                      f"{float(cfg.get('intraday_leverage_floor', 1.0) or 1.0):g}x intraday leverage, so it is not "
                      'traded intraday.')
    return 'margin', 'Not enough free capital for the margin this trade needs.'


def _not_placed_why(u, sym: str, o) -> str:
    """Text for an order that did not go out. Never points the user to a row that does not exist."""
    import time as _time
    if o is not None:                                   # a row exists: the broker refused it
        return 'FYERS rejected the order (the rejected order and its reason are on the Trades page).'
    if _time.time() - _ENTRY_COOLDOWN.get((u.id, sym), 0) < _ENTRY_COOLDOWN_SECONDS:
        return (f'FYERS refused an order for this stock in the last {_ENTRY_COOLDOWN_SECONDS // 60} minutes, so it '
                'is not sent again yet.')
    return ('The order was not sent (the connection to FYERS was not available at that moment); no order was '
            'created. The signal is looked at again on the next pass.')


def _size_why(capital_eff, risk_pct, risked_qty: int) -> str:
    """Text for a trade that sizes to less than one share: the real reason, not always "risk too small"."""
    if not (capital_eff and capital_eff > 0):
        return "Your trading capital for today is ₹0 (after today's booked losses), so no trade can be sized."
    if not (risk_pct and risk_pct > 0):
        return 'Your risk per trade is set to 0%, so no trade can be sized.'
    if risked_qty >= 1:
        return 'One share of this stock costs more than the largest position your capital allows.'
    return 'Your risk per trade is too small to buy even one share at this stop distance.'


def _orb_cost_stop(order: Order, px: float, cfg: dict) -> float | None:
    """ORB cost stop (key `orb_cost_stop_at_r`, 0 = off): once an ORB auto trade is `at_r` R in profit (R from its
    ORIGINAL stop), its stop moves to the entry plus the trade's round-trip charges and a slippage allowance
    (`orb_cost_stop_slip_bps` a side), so from then on it can no longer end as a loss. Owner decision 2026-12-29 on
    the 5-year leak-proof study (rockstar-model research/leak_proof): at +0.5R the worst losing stretch was smaller
    in every year and the money higher in 4 of 5. Returns the new stop when it should move NOW, else None: only ORB
    auto rows, once (be_moved), only while the stop is still the original one (a stop the user moved either way is
    theirs), only ever tightening, and only while the price is still clear of the new level (a stop placed through
    the price would fire at once)."""
    try:
        at_r = float((cfg or {}).get('orb_cost_stop_at_r', 0) or 0)
        slip = float((cfg or {}).get('orb_cost_stop_slip_bps', 3) or 0) / 1e4
    except (TypeError, ValueError):
        return None
    if at_r <= 0 or px is None or getattr(order, 'source', None) != 'auto' or getattr(order, 'be_moved', 0):
        return None
    fill, init, qty = order.fill_price, order.init_stop, int(order.qty or 0)
    if not fill or not init or qty <= 0 or order.side not in ('LONG', 'SHORT'):
        return None
    if order.stop is not None and abs(float(order.stop) - float(init)) > 1e-6:
        return None              # the stop was moved already (by the user, in the app or in FYERS): theirs, left alone
    if not exit_engine.reached_r(order.side, fill, init, px, at_r):
        return None
    from math import ceil
    from .charges import round_trip_charges
    from .broker_orders import tick_size
    per_share = round_trip_charges(fill * qty, fill * qty)['total'] / qty + 2 * slip * fill
    t = tick_size(_fy_symbol(order.symbol)) or 0.05
    if order.side == 'LONG':
        new = ceil(round((fill + per_share) / t, 6)) * t
        ok = new < px - t / 2 and (order.stop is None or new > order.stop)
    else:
        new = floor(round((fill - per_share) / t, 6)) * t
        ok = new > px + t / 2 and (order.stop is None or new < order.stop)
    return round(new, 2) if ok else None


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

    # 2a) ORB cost stop: at +orb_cost_stop_at_r the stop goes to entry + charges (ORB auto rows only).
    cs = _orb_cost_stop(order, px, cfg)
    if cs is not None:
        order.stop = cs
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
        # An ORB limit at the OR edge fills in paper only when the price trades THROUGH it (key
        # `paper_orb_limit_fill_through`, default on): a touch is not proof a resting order there was filled.
        through = _orb_limit(order) and bool((cfg or {}).get('paper_orb_limit_fill_through', True))
        # PAPER vs LIVE (known, not modelled): paper fills the WHOLE quantity once the price trades through. Live, a
        # limit can fill in part (the row then follows FYERS's filled quantity, and an unfilled rest is cancelled at
        # the cutoff). Paper sees only the last traded price - no volume traded at the level - so there is no
        # evidence to size a partial fill from; a full fill is the only honest choice here.
        if _entry_triggered(order, px, through=through):
            order.status = 'open'
            # A resting LIMIT fills AT its price (or better) — you don't cross the spread to get in — so
            # the fill is the entry level, with no adverse entry slippage. (Exit/stop slippage still
            # applies, since those are market-ish fills.)
            order.fill_price = order.entry
            order.filled_at = datetime.utcnow()
            if order.init_stop is None:
                order.init_stop = order.stop   # capture the ORIGINAL stop for 1R math
            decision_log.on_fill(order)        # pure recording; never raises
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


# Fallbacks used only when config.json carries no value. They must equal config.json's own values
# (tests/test_entries_audit.py checks it), so a missing key can never change behaviour.
_DEFAULT_SQUARE_OFF = '15:00'
_DEFAULT_MAX_TRADES_PER_SYMBOL = 2
# Rows the app itself opened: the two auto strategies and orders placed from the app's own form ('manual') or
# from the radar's place-order button ('signal').
_APP_SOURCES = ('auto', 'auto_smc', 'manual', 'signal')
# FYERS squares intraday positions off by itself from 15:20, so the app's own square-off is never later than this.
_LATEST_SQUARE_OFF = '15:19'
_ENTERED_STATES = ('open', 'closed')          # an order that filled, at least partly (see _resolve_entry)


def _book(user, mode: str | None = None) -> tuple:
    """(mode, sim) of the book the user is trading now: live rows for a live account, paper rows otherwise
    (as _day_pnl), and the practice-simulation rows (sim=1) while the user is in practice, the real rows (sim=0)
    otherwise. (_day_pnl itself always reads sim=0: the loss limit is real money only.) Limits count this book
    alone: a practice loss or a paper position must never use up a real limit (or the reverse). `mode`, when
    given, overrides the live/paper choice: the entry passes give the mode the order they write will carry."""
    return (mode or ('live' if _is_live(user) else 'paper')), (1 if getattr(user, 'sim_enabled', 0) else 0)


def _trades_today(db: Session, user_id: int, sym: str, today: str, mode: str | None = None) -> int:
    """Count of auto trades for this symbol today in the book being traded (any direction, both auto sources):
    orders that ENTERED (filled at least partly) plus orders the broker REJECTED - so a stock the broker keeps
    rejecting stops being re-sent once the limit is reached, as before the 2026-12-18 audit. A ticket that was
    skipped, withdrawn or expired, and an order cancelled unfilled, are not trades and use up nothing.

    The re-entry model allows multiple, BOTH-DIRECTION trades per symbol across the day up to
    `max_trades_per_symbol` (config.json: 2). Concurrency is capped separately to 1 by the held-position set
    at each call site, so this only limits total re-entries, not simultaneous stacking."""
    from datetime import timezone as _tz
    from radar.utils import IST
    u = db.get(User, user_id)
    bmode, bsim = _book(u, mode) if u is not None else ((mode or 'paper'), 0)
    rows = (db.query(Order).filter(Order.user_id == user_id, Order.symbol == sym,
                                   Order.source.in_(('auto', 'auto_smc')),
                                   Order.status.in_(_ENTERED_STATES + ('rejected',)),
                                   Order.sim == bsim, Order.mode == bmode)
            .order_by(Order.created_at.desc()).limit(25).all())
    return sum(1 for o in rows if o.created_at and
               o.created_at.replace(tzinfo=_tz.utc).astimezone(IST).date().isoformat() == today)


def _trading_times(sdata: dict, cfg: dict) -> tuple:
    """(new-trade cutoff, square-off time) in force for the user, as HH:MM, clamped where they are read: the
    square-off is never after 15:19 (FYERS closes intraday positions itself from 15:20) and the cutoff never
    after the square-off. Settings saved before those checks existed, or a user value mixed with a global one,
    can then never open an entry that is squared off at once."""
    square = str(sdata.get('square_off_time', cfg.get('square_off_time', _DEFAULT_SQUARE_OFF)) or _DEFAULT_SQUARE_OFF)
    square = min(square, _LATEST_SQUARE_OFF)
    cutoff = str(sdata.get('new_trade_cutoff', cfg.get('new_trade_cutoff', '14:30')) or '14:30')
    return min(cutoff, square), square


def _entries_cut_off(sdata: dict, cfg: dict, *, sim: bool) -> bool:
    """True when new auto-trade ENTRIES should stop for the day: now (IST) is at/after the per-user
    `new_trade_cutoff` (default 14:30). A late entry has little runway before the square-off, so we
    simply stop opening fresh positions past this time. This gates ENTRIES only — open positions
    still take their reversal/stop/target exits and the end-of-session square-off. Sim is accelerated
    practice on an arbitrary wall clock, so the real-time cutoff never applies there."""
    if sim:
        return False
    from radar.utils import now_ist
    return now_ist().strftime('%H:%M') >= _trading_times(sdata, cfg)[0]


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


def _entry_hours_why(sdata: dict, cfg: dict, *, sim: bool, smc: bool = False):
    """None when new entries may be opened now, else the sentence naming the rule that stops them (with the
    actual times): before the open, SMC's 10:00 start, ORB's midday no-entry window, or the new-trade cutoff."""
    if sim:
        return None
    from radar.utils import now_ist
    now = now_ist().strftime('%H:%M')
    if _before_session_open(sdata, cfg, sim=sim):
        return (f"The market's regular session has not opened yet: new trades are opened from "
                f"{str(cfg.get('open_range_start', '09:15') or '09:15')} (it is {now}).")
    if smc and _before_smc_settle(sdata, cfg, sim=sim):
        return f'SMC opens no trade before {_SMC_OPEN_SETTLE} (it is {now}).'
    if not smc and _in_no_entry_window(sdata, cfg, sim=sim):
        return ('Inside the midday no-entry window for ORB ('
                f"{sdata.get('orb_no_entry_start', cfg.get('orb_no_entry_start', ''))} to "
                f"{sdata.get('orb_no_entry_end', cfg.get('orb_no_entry_end', ''))}): no new ORB trade is opened "
                f'in it (it is {now}).')
    if _entries_cut_off(sdata, cfg, sim=sim):
        return f'After your new-trade cutoff: new entries stop at {_trading_times(sdata, cfg)[0]} (it is {now}).'
    return None


# SMC order guards (fixed, not settings): no SMC entry before the open has settled, and at most this many
# new SMC entries per engine pass, so a burst of correlated signals cannot all fire in the same second.
_SMC_OPEN_SETTLE = '10:00'       # SMC opens no trade before this (owner's rule, 2026-12-14)
_SMC_BREAK_FROM = '09:30'        # ...and the structure break it follows must come from a candle at or after this
_SMC_MAX_NEW_PER_PASS = 2


def _before_smc_settle(sdata: dict, cfg: dict, *, sim: bool) -> bool:
    """True when now (IST) is BEFORE the SMC opening-settle time (10:00).
    The first minutes after the open are the noisiest — zones/structure are unsettled and price whipsaws,
    so SMC's premium/discount OB-tap fires a burst of correlated entries on the opening candles (observed:
    7 shorts at 09:21). Holding SMC entries until the range settles avoids that. ORB is unaffected (it
    waits for the opening range + breakout naturally). Not applied in sim. Gates new entries only."""
    if sim:
        return False
    settle = _SMC_OPEN_SETTLE
    from radar.utils import now_ist
    return now_ist().strftime('%H:%M') < settle


def _smc_rule_d_why(plan: dict, side: str, sdata: dict, cfg: dict):
    """Rule D (owner's yes 31 Dec 2026; 5-year test in the model repo, research/smc_entry), paper and live
    alike, when `smc_rule_d` is on: the reason to skip, or None. The rule itself is radar.smc_engine.rule_d_why
    (shared with the simulation and the backtest tool)."""
    if not bool(sdata.get('smc_rule_d', cfg.get('smc_rule_d', False))):
        return None
    from radar.smc_engine import rule_d_why
    return rule_d_why(plan, side)


def _smc_after_structure_break(opp: dict, side: str, today: str, *, sim: bool) -> bool:
    """SMC auto-trades only AFTER a structure break in the trade's direction (owner's rule, 2026-12-14).

    The stock's most recent break of structure - a BOS or a CHoCH, as drawn by the LuxAlgo indicator - must
    point the way of the trade: bullish for a LONG, bearish for a SHORT. An order-block tap or a liquidity
    sweep on its own is a level, not a decision; the break is the market showing its hand.

    The break must also be TODAY'S, and from a candle at or after 09:30:
      * a break carried over from an earlier session says nothing about today;
      * the first candles of the day routinely "break" yesterday's levels on the opening gap alone, and
        fade.
    (Separately, SMC opens no trade before 10:00 - `_before_smc_settle`. Over the year a break from 09:30
    on was the better condition; requiring it from 10:00 too made the result worse.)
    Practice simulation runs on its own clock and dates, so only the direction is checked there."""
    b = (opp or {}).get('structure_break') or {}
    want = 'BULLISH' if side == 'LONG' else 'BEARISH' if side == 'SHORT' else None
    if not want or str(b.get('bias') or '').upper() != want:
        return False
    if sim:
        return True
    when = str(b.get('time') or '')
    return when[:10] == today and when[11:16] >= _SMC_BREAK_FROM


_SMC_STOP_LABELS = {'order_block': 'OB stop', 'sweep': 'sweep-wick stop', 'structure': 'structure stop',
                    'atr': 'ATR stop', 'atr_floor': 'daily-ATR floor stop', 'liquidity': 'beyond-liquidity stop'}


def _smc_stop_label(plan: dict, cfg: dict) -> str:
    """The order note's stop label: what ACTUALLY set the plan's stop (`stop_source`), e.g. 'daily-ATR floor
    stop (OB at 99.5)' - not a guess from the trigger. Plans without `stop_source` keep the previous label."""
    src = (plan or {}).get('stop_source')
    if src in _SMC_STOP_LABELS:
        label = _SMC_STOP_LABELS[src]
        basis, level = plan.get('stop_basis'), plan.get('stop_level')
        if basis and basis != src and level is not None:
            label += f" ({ {'order_block': 'OB', 'sweep': 'sweep wick', 'structure': 'swing'}.get(basis, basis)} at {level})"
        return label
    return ('OB stop' if (plan or {}).get('in_fresh_ob')
            else 'structure stop' if str(cfg.get('smc_stop_mode', 'ob_atr')) == 'structure' else 'ATR stop')


def _smc_price_stale(opp: dict, cfg: dict):
    """Per-stock freshness (audit S-B7, `smc_require_fresh_price`, default ON): the SMC plan is priced on the
    stock's last tick; a market order must not be sent off a price older than `market_feed_stale_seconds`
    (the stock stopped ticking, or the radar row is left over). Fails CLOSED: a row without a readable,
    timezone-aware price time, or one more than 2 s in the future (beyond clock skew), is treated as stale.
    Returns the reason, or None when fresh."""
    if not bool(cfg.get('smc_require_fresh_price', True)):
        return None
    pt = (opp or {}).get('price_time')
    if not pt:
        return 'The setup carries no price time, so it cannot be shown to be current.'
    try:
        from datetime import datetime as _dt
        from radar.utils import now_ist
        t = _dt.fromisoformat(str(pt))
        if t.tzinfo is None:
            return 'The setup\'s price time has no time zone, so it cannot be shown to be current.'
        age = (now_ist() - t).total_seconds()
    except (TypeError, ValueError):
        return 'The setup\'s price time is unreadable, so it cannot be shown to be current.'
    if age < -2:
        return f'The setup\'s price time is {int(-age)} s in the future (clock mismatch): not trusted.'
    limit = float(cfg.get('market_feed_stale_seconds', 30) or 30)
    if age > limit:
        return f'The last price of this stock is {int(age)} s old (more than {limit:g} s): the setup is not current.'
    return None


def _smc_rr_now_why(side: str, price, stop, target, cfg: dict, check_rr: bool = True):
    """The SMC ticket re-checked at the price it will actually be filled near (`price`: the live price at
    placement / confirmation): the stop must be on the loss side and the target on the profit side of that
    price, and the net reward:risk there (round-trip cost `estimated_roundtrip_cost_pct`, as the plan's) must
    still be >= `smc_min_net_reward_risk` (2.0). A plan priced on a tick seconds earlier is not enough - a
    market order is filled at the price of the moment. Returns the reason, or None when it still holds."""
    try:
        px, st_ = float(price), float(stop)
        tg = None if target is None else float(target)      # a let-run ticket has no target: stop side only
    except (TypeError, ValueError):
        return 'The live price, stop or target is not available, so reward-to-risk cannot be checked now.'
    if px <= 0:
        return 'No live price, so reward-to-risk cannot be checked now.'
    d = 1 if side == 'LONG' else -1
    if (px - st_) * d <= 0:
        return f'The price {px:g} is already at or beyond the stop {st_:g}.'
    if tg is None:
        return None
    if (tg - px) * d <= 0:
        return f'The price {px:g} is already at or beyond the target {tg:g}.'
    if not check_rr:
        return None
    min_rr = float(cfg.get('smc_min_net_reward_risk', 2.0) or 2.0)
    cost = px * float(cfg.get('estimated_roundtrip_cost_pct', 0.15) or 0.0) / 100.0
    rr = (abs(tg - px) - cost) / abs(px - st_)
    if rr < min_rr:
        return (f'At the current price {px:g} the net reward-to-risk is {rr:.2f}, below the minimum of {min_rr:g} '
                f'(stop {st_:g}, target {tg:g}).')
    return None


def _smc_confirm_why(db, user, o, cfg: dict):
    """SEMI Confirm of an SMC ticket: the same checks the auto entry makes at placement, made NOW on the ticket as
    it stands (the owner may have edited its stop / quantity): the stock's SMC price is current
    (`_smc_price_stale`, not in a practice simulation) and the ticket's net reward:risk at the live price is still
    >= smc_min_net_reward_risk with the stop / target on the right sides (`_smc_rr_now_why`). Returns the
    reason to refuse (the ticket is kept: confirm again or edit it), or None."""
    if o.source != 'auto_smc' or not bool(cfg.get('smc_recheck_rr_at_placement', True)):
        return None
    sym = watchpins.bare(o.symbol)
    try:
        rows = {watchpins.bare(x.get('symbol') or ''): x for x in ((scanners.smc_state(db, user) or {}).get('opportunities') or [])}
    except Exception:
        rows = {}
    x = rows.get(sym)
    if x is None:
        return 'the SMC setup could not be read to re-check its price'
    if not user.sim_enabled:
        why = _smc_price_stale(x, cfg)
        if why:
            return why.rstrip('.')
    px = _price_map(db, user).get(sym) or x.get('price')
    enforce = bool((user_settings(user.settings.data if user.settings else None) or {}).get(
        'smc_enforce_min_rr', cfg.get('smc_enforce_min_rr', True)))
    why = _smc_rr_now_why(o.side, px, o.stop, o.target, cfg, check_rr=enforce)
    return why.rstrip('.') if why else None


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
    # The loss limit is checked FIRST: pressing "Stop trading" must not switch off the automatic flatten
    # for positions that are still open.
    if loss_pct > 0 and capital > 0 and day_pnl <= -(loss_pct / 100.0) * capital:
        return True, f'daily loss limit hit ({loss_pct:g}% of capital)', True
    if halted:
        return True, 'trading halted (manual kill switch)', False
    if max_concurrent > 0 and open_count >= max_concurrent:
        return True, f'max concurrent positions ({max_concurrent})', False
    if max_trades > 0 and opened_today >= max_trades:
        return True, f'max trades/day ({max_trades})', False
    if pause_after > 0 and len(recent_pnls) >= pause_after and all(p <= 0 for p in recent_pnls[-pause_after:]):
        return True, f'{pause_after} consecutive losers — paused', False
    return False, '', False


def _day_pnl(db: Session, user: User, pm: dict, limit: float | None = None) -> float:
    """Today's net P&L for the kill switch: realised on trades closed today plus mark-to-market on what is
    still open. Only the book the user is actually trading counts: live rows for a live user, paper rows
    otherwise, and never practice-simulation rows. (A sim loss must not flatten real positions, and a
    paper profit must not hide a real loss.)

    `limit` (the breach level in rupees, negative) is given by the account gate. It enables ONE narrow relief for a
    live account, and nothing else: see _tradebook_relief. Without it the figure is exactly the rule above."""
    from radar.utils import now_ist
    today = now_ist().date()
    mode = 'live' if (getattr(user, 'trading_mode', 'paper') == 'live' and not user.sim_enabled) else 'paper'
    total = 0.0
    per: dict = {}                                    # the same rows per stock (for the relief only; `total` is not built from it)
    for o in db.query(Order).filter(Order.user_id == user.id, Order.sim == 0, Order.mode == mode,
                                    Order.status.in_(('closed', 'open'))).all():
        v = 0.0
        if o.status == 'closed':
            if _ist_date(o.closed_at) == today:
                total += (o.pnl or 0.0)
                v = (o.pnl or 0.0)
        else:
            px = pm.get(watchpins.bare(o.symbol))
            ref = o.fill_price if o.fill_price is not None else o.entry
            total += (o.booked_pnl or 0.0)
            v = (o.booked_pnl or 0.0)
            if px and ref:
                total += (px - ref) * _remaining(o) * (1 if o.side == 'LONG' else -1)
                v += (px - ref) * _remaining(o) * (1 if o.side == 'LONG' else -1)
        per[watchpins.bare(o.symbol)] = per.get(watchpins.bare(o.symbol), 0.0) + v
    if mode == 'live':
        # Owner's rule (2026-12-16): the daily loss limit covers the WHOLE FYERS intraday account, manual trades
        # included. Never less protective than the app's own figure: the worse of the two counts.
        acct = _broker_day_pnl(db, user)
        if acct is not None:
            if limit is not None and total <= limit < acct:
                # The breach comes from the app's ROWS alone; FYERS's own account figure does not breach. The rows
                # may be out of date about stocks the user has since traded by hand (owner's case 2026-12-17: rows
                # -6,372, account -1,692 after a hand recovery). Work the account figure out again from today's FILLS.
                # Lifting the block takes BOTH that fill-derived figure and FYERS's own to be above the limit.
                relief = _tradebook_relief(db, user, pm, per)
                if relief is not None:
                    # FYERS's own figure once more: the relief may have re-read the positions, and a breach that
                    # fresher read shows must count in THIS call, not the next one.
                    again = _broker_day_pnl(db, user)
                    fig = min(relief, acct) if again is None else min(relief, acct, again)
                    if fig <= limit:
                        _relief_forget(user)
                    return fig
            total = min(total, acct)
            if limit is not None and total <= limit:
                _relief_forget(user)                  # a breach without relief (also one FYERS's own figure shows)
    return total


_RELIEF_SECONDS = 31            # at most one ROUTINE trade-book read per user in this time (a failed read counts)
# FYERS's last price is used for a held hand-touched stock (one the app's feed has no price for) only from a positions
# read this recent; an older one is re-read. A position held off the feed needs this EVERY pass, so that routine
# refresh has its OWN allowance - one read per 20 s - apart from the extra reads that settle a failed guard: hand
# fills arriving while such a position is held must not find the allowance already spent on prices (the relief would
# drop: block and flatten). Worst case per user and pod: 2 routine trade-book reads + 3 price reads + 8 settle reads
# a minute.
_RELIEF_LTP_SECONDS = 20
_RELIEF_EXTRA_PER_MINUTE = 8    # extra reads (trade book or positions) a minute per user to settle a failed guard
_RELIEF_PRICE_AT: dict = {}     # user id -> monotonic time of the last positions re-read made only for a fresh price
import threading as _threading  # noqa: E402  (kept with the relief so HEAD's import block is untouched)
_RELIEF_LOCK = _threading.Lock()
_RELIEF_BOOK: dict = {}         # user id -> (monotonic time, fills or None): the last trade-book read for the relief
_RELIEF_EXTRA: dict = {}        # user id -> [monotonic times of the extra reads in the last minute]
_RELIEF_LAST: dict = {}         # user id -> (IST day, figure): the last relief figure worked out in market hours


def _relief_read_book(db: Session, user: User):
    """ONE governed read of today's trade book, kept (a failure too) as the user's latest."""
    import time as _time
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return None
    fills = None
    try:
        from .broker_orders import fetch_tradebook_fills
        fills = fetch_tradebook_fills(app_id, token, protective=False)   # breaker open -> fails fast -> no relief
    except Exception:
        fills = None
    with _RELIEF_LOCK:
        _RELIEF_BOOK[user.id] = (_time.monotonic(), fills)
    return fills


def _relief_fills(db: Session, user: User):
    """(fills or None, age in seconds) of the trade book for the relief: the kept read while it is younger than
    _RELIEF_SECONDS, else a new one."""
    import time as _time
    with _RELIEF_LOCK:
        hit = _RELIEF_BOOK.get(user.id)
    if hit and _time.monotonic() - hit[0] < _RELIEF_SECONDS:
        return hit[1], _time.monotonic() - hit[0]
    return _relief_read_book(db, user), 0.0


def _relief_extra_read(uid) -> bool:
    """May one more extra read be made for this user now (at most _RELIEF_EXTRA_PER_MINUTE a minute)? Counts it."""
    import time as _time
    now = _time.monotonic()
    with _RELIEF_LOCK:
        recent = [t for t in _RELIEF_EXTRA.get(uid, ()) if now - t < 60.0]
        ok = len(recent) < _RELIEF_EXTRA_PER_MINUTE
        if ok:
            recent.append(now)
        _RELIEF_EXTRA[uid] = recent
    return ok


def _relief_price_read(uid) -> bool:
    """May the positions be re-read now just to refresh FYERS's last price (at most once per _RELIEF_LTP_SECONDS)?
    Counts it."""
    import time as _time
    now = _time.monotonic()
    with _RELIEF_LOCK:
        ok = now - _RELIEF_PRICE_AT.get(uid, -1e9) >= _RELIEF_LTP_SECONDS
        if ok:
            _RELIEF_PRICE_AT[uid] = now
    return ok


def _relief_forget(user: User) -> None:
    """In market hours the figure has breached without relief: the verdict kept for after hours is dropped, so a later
    after-hours read (FYERS's positions list emptied in the evening, say) cannot bring an old relief back."""
    try:
        if _book_hours():
            with _RELIEF_LOCK:
                _RELIEF_LAST.pop(user.id, None)
    except Exception:
        pass


def _relief_figure(db: Session, user: User, pm: dict, app_per: dict, fills, snap):
    """(figure, None) from the given trade book and positions read, or (None, what failed):
      'none'       nothing to work from: no readable book, or no hand-placed fill in it
      'book'       the trade book is BEHIND the app: an order the app's rows know has filled is missing from it
      'positions'  the trade book and FYERS's positions disagree on what is held in a hand-touched stock
      'price'      a hand-touched stock is held and no usable price is known for it
    The last three may be a cached read lagging the other: the caller re-reads before giving up."""
    import math
    import time as _time
    from radar.utils import now_ist
    from .broker_orders import EQUITY_INTRADAY_PRODUCTS
    if not fills:
        return None, 'none'
    by_sym: dict = {}
    by_order: dict = {}
    for f in fills:
        sym = str(f.get('symbol') or '')
        if not (sym.startswith('NSE:') and sym.endswith('-EQ')) or f.get('product') not in EQUITY_INTRADAY_PRODUCTS:
            continue
        s = by_sym.setdefault(watchpins.bare(sym), {'buy': 0.0, 'sell': 0.0, 'net': 0, 'hand': False})
        val = f['qty'] * f['price']
        if f['side'] > 0:
            s['buy'] += val; s['net'] += f['qty']
        else:
            s['sell'] += val; s['net'] -= f['qty']
        if not _app_tagged(f.get('tag')):
            s['hand'] = True
        if f.get('order_id'):
            by_order[f['order_id']] = by_order.get(f['order_id'], 0) + f['qty']
    hand = {k for k, v in by_sym.items() if v['hand']}
    if not hand:
        return None, 'none'
    # Staleness guard: every fill the app's rows know of in a hand-touched stock must be in the trade book.
    today = now_ist().date()
    for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                    Order.status.in_(('open', 'closed'))).all():
        if watchpins.bare(o.symbol) not in hand:
            continue
        if o.status == 'closed' and _ist_date(o.closed_at) != today:
            continue
        if o.source != 'fyers' and o.broker_order_id:                # the app's own entry (an adopted row has none)
            need = 1 if o.fyers_merged else int(o.qty or 0)
            if by_order.get(str(o.broker_order_id), 0) < max(1, need):
                return None, 'book'
        if o.status == 'closed':
            leg = {'stop': o.stop_order_id, 'target': o.target_order_id}.get(o.exit_reason)
            for bid in (leg, o.exit_order_id):
                if bid and bid not in (_EXIT_WANTED, _EXIT_UNCONFIRMED) and by_order.get(str(bid), 0) < 1:
                    return None, 'book'
    pos = (snap or {}).get('eq_per_symbol')
    if pos is None:
        return None, 'positions'
    try:
        snap_age = _time.time() - float(snap.get('ts') or 0)
    except (TypeError, ValueError):
        return None, 'positions'
    total = 0.0
    for sym in sorted(hand):
        s = by_sym[sym]
        row = pos.get(sym)
        try:
            if row is None or int(row.get('net_qty') or 0) != s['net']:
                return None, 'positions'                             # the book and the positions disagree: one is behind
        except (TypeError, ValueError):
            return None, 'positions'
        pnl = s['sell'] - s['buy']
        if s['net']:
            px = pm.get(sym)
            try:
                if px:
                    px = float(px)                                   # the app's own feed price
                elif snap_age <= _RELIEF_LTP_SECONDS:
                    px = float((row or {}).get('ltp') or 0)          # FYERS's last price, from a read of the last seconds
                else:
                    return None, 'price'                             # only an old snapshot's price: not usable
            except (TypeError, ValueError):
                return None, 'price'
            if not (math.isfinite(px) and px > 0):
                return None, 'price'
            pnl += s['net'] * px
        total += pnl
    for sym, v in app_per.items():
        if sym not in hand:
            total += v
    return (total, None) if math.isfinite(total) else (None, 'none')


def _tradebook_relief(db: Session, user: User, pm: dict, app_per: dict) -> float | None:
    """The day figure worked out from HARD FILL DATA - today's trade book, never FYERS's P&L numbers - or None when
    it cannot be worked out with certainty (then nothing changes: the limit stays as it was).

    Only cash-equity intraday fills (NSE *-EQ; INTRADAY / CO / BO) count. A stock is HAND-TOUCHED when the trade book
    has at least one FILL in it whose order tag is not the app's (rr... / sw...). For a hand-touched stock:
        P&L = sell value - buy value + net quantity x price
    (the mark-to-market identity; price = the app's feed price, else FYERS's last price if above 0 and from a positions
    read of the last few seconds). Every other stock keeps the app rows' own figure. The result is the sum.

    None - no relief - when anything is unknown, failed, empty or not a finite number:
      * the trade book can't be read, or has no hand-placed fill at all (nothing the rows could be out of date about);
      * the trade book is BEHIND the app for a hand-touched stock: an order the app's rows know has filled (their own
        entry; the stop / target / exit a closed row closed on) is missing from it or shows fewer shares;
      * the trade book disagrees with FYERS's positions on the net quantity of a hand-touched stock;
      * a hand-touched stock is still held and no price is known for it.
    The trade book is read at most once in 31 s and the positions come from the shared ~45 s snapshot, so right after a
    new fill one of them lags the other and a guard fails on CACHED data. That must not flip the limit back on for half
    a minute (nor flatten the position just opened): a guard that fails on a KEPT read is checked again on a read made
    in the same call - the trade book first, then the positions - at most 8 such extra reads a minute per user (the routine refresh of
    FYERS's last price for a stock held off the feed has its own allowance: one positions read per 20 s). Only a
    failure on data read in this call, or with no extra read left, means no relief.

    Outside market hours nothing is read: the figure last worked out in market hours TODAY stands (a block the relief
    had lifted must not come back at 15:31 just because the reads stop)."""
    try:
        return _tradebook_relief_unsafe(db, user, pm, app_per)
    except Exception as e:                            # the relief is an extra: any error in it = no relief
        print(f'[order-engine] loss-limit relief skipped (user {user.id}): {type(e).__name__}')
        return None


def _tradebook_relief_unsafe(db: Session, user: User, pm: dict, app_per: dict) -> float | None:
    import time as _time
    from radar.utils import now_ist
    uid, today = user.id, now_ist().date().isoformat()
    if not _book_hours():
        with _RELIEF_LOCK:
            last = _RELIEF_LAST.get(uid)
        return last[1] if (last and last[0] == today) else None
    fills, book_age = _relief_fills(db, user)
    snap = _broker_intraday(db, user)
    book_fresh, snap_fresh = book_age == 0.0, False   # read during THIS call? (a kept read may lag the other one)
    fig, why = _relief_figure(db, user, pm, app_per, fills, snap)
    for _ in range(2):                                # at most: the trade book again, then the positions again
        if fig is not None or why == 'none':
            break
        if why in ('book', 'positions') and not book_fresh and _relief_extra_read(uid):
            fills, book_fresh = _relief_read_book(db, user), True
        elif not snap_fresh and ((why == 'price' and (_relief_price_read(uid) or _relief_extra_read(uid)))
                                 or (why == 'positions' and _relief_extra_read(uid))):
            try:
                from .broker_orders import invalidate_broker_pnl
                own = scanners._own_broker(db, user)
                if own is not None:
                    invalidate_broker_pnl(own.app_id)
            except Exception:
                pass
            snap, snap_fresh = _broker_intraday(db, user), True
        else:
            break                                     # both were read in this call (or no extra read is left): a real failure
        fig, why = _relief_figure(db, user, pm, app_per, fills, snap)
    with _RELIEF_LOCK:
        if fig is not None:
            _RELIEF_LAST[uid] = (today, fig)
        else:
            _RELIEF_LAST.pop(uid, None)
    return fig


def _realized_today(db: Session, user: User) -> float:
    """Today's REALISED auto P&L in the book the user is trading now (closed-today auto/auto_smc orders, no
    open mark-to-market): live P&L for a live account, paper for paper, practice simulation apart. Added to
    the morning capital by `_effective_capital` - paper or practice profits must never size real trades."""
    from radar.utils import now_ist
    today = now_ist().date()
    sim = 1 if getattr(user, 'sim_enabled', 0) else 0
    mode = 'live' if (_is_live(user)) else 'paper'
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from radar.utils import IST
    lo = _dt(today.year, today.month, today.day, tzinfo=IST).astimezone(_tz.utc).replace(tzinfo=None)
    return sum((o.pnl or 0.0) for o in db.query(Order).filter(
        Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')), Order.status == 'closed',
        Order.sim == sim, Order.mode == mode, Order.closed_at >= lo, Order.closed_at < lo + _td(days=1)).all())


def _is_live(u: User) -> bool:
    return getattr(u, 'trading_mode', 'paper') == 'live' and not getattr(u, 'sim_enabled', 0)


def _NO_FIGURE_WHY(u: User) -> str:
    """Why there is no account figure to trade from today, in the user's terms."""
    if _is_live(u):
        return "Today's account figure has not been read from FYERS yet (log in), so no live trade is placed."
    return 'Your paper account could not be valued just now (swing holdings unreadable), so no trade is placed.'


def _trading_capital(db: Session, u: User, sdata: dict, cfg: dict, *, for_loss_limit: bool = False):
    """Today's INTRADAY capital for the account - the one figure risk per trade, position size and the daily
    loss limit are worked out from. See server/capital.py: one account, one capital; intraday is the cash left
    after the swing share. Read-only here (the morning figure is taken by capital.refresh_all at the start of
    the pass). None = live account with no figure yet: no new trades."""
    from . import capital
    return capital.intraday_capital(db, u, cfg, for_loss_limit=for_loss_limit)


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
        # on demand, at most one read a minute (dropped early when the order socket reports an account event)
        return max(0.0, float(broker_orders.fetch_funds(app_id, token, max_age=60)) * pct / 100.0)
    except Exception:
        return None


def _smc_risk_pct(sdata: dict, cfg: dict) -> float:
    """SMC's own risk per trade (smc_risk_pct, default 0.5%), kept smaller than ORB's because SMC has shown no
    edge after costs in any full-year test. Never larger than the user's general risk_pct: lowering that
    lowers SMC too. Falls back to risk_pct when no SMC value is set anywhere."""
    general = float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0)
    own = sdata.get('smc_risk_pct', cfg.get('smc_risk_pct'))
    try:
        own = float(own) if own not in (None, '') else None
    except (TypeError, ValueError):
        own = None
    if own is None or own <= 0:
        return general
    return min(own, general) if general > 0 else own


def _exec_mode(u: User, sdata: dict, cfg: dict, strat: str) -> str:
    """Per-strategy execution mode: 'manual' (engine doesn't auto-trade it — you place it), 'semi' (engine
    prepares the order as awaiting; you tap Confirm), or 'auto' (engine fires). The user's EXPLICIT
    per-strategy setting wins; when unset it falls back to the user's LEGACY auto flag (auto_paper_trade,
    AND auto_trade_smc for SMC) so existing users keep their exact behaviour now that auto_paper_trade is
    no longer the master gate. (There is no config default for the modes, so this fallback governs.)"""
    key = 'orb_exec_mode' if strat == 'orb' else 'smc_exec_mode'
    m = sdata.get(key, cfg.get(key))
    if m in ('manual', 'semi', 'auto'):
        return m
    if strat == 'smc':
        return 'manual'      # SMC is signals-only unless the user explicitly chooses semi/auto
    return 'auto' if bool(getattr(u, 'auto_paper_trade', 0)) else 'manual'


# How long an order that was sent without a reply may stay unmatched in the broker's order book before we
# conclude it never arrived (seconds).
_UNCONFIRMED_GRACE_SECONDS = 90


def _place_auto_order(db: Session, u: User, *, symbol, side, qty, entry, stop, target, order_type,
                      source, margin_used, note, sdata, cfg, app_id=None, token=None, exec_mode='auto',
                      signal=None, account=None):
    """The ONE bridge from an auto signal to an order. By exec_mode:
      * 'auto' — fire now: a REAL FYERS order when the user opted into live auto AND has a live broker with
        a fresh token; else a PAPER (simulated) order. Paper behaviour is byte-for-byte unchanged.
      * 'semi' — create the order as `awaiting` and DO NOT hit the broker (or the paper fill) until
        the user taps Confirm (see /api/orders/<id>/confirm). The live/paper nature is still decided here.
    SAFETY (real money): B1 — a LIVE order (fired now, or on later confirm) REQUIRES a protective stop; a
    no-stop live order is refused. The row is added+flushed before the broker call so the broker id is
    recorded on it (the reconciliation anchor). Returns the Order; a live rejection marks status='rejected'.
    LIVE vs paper is decided solely by the user's own `trading_mode` (the existing paper|live switch) —
    there is no separate opt-in flag.
    `signal` (the radar row / SMC opportunity) and `account` are used ONLY by the decision log."""
    live = (getattr(u, 'trading_mode', 'paper') == 'live'
            and bool(app_id) and bool(token) and not u.sim_enabled)
    if live and not stop:
        return None   # B1: never place a live order without a protective stop
    if live:
        import time as _time
        if _time.time() - _ENTRY_COOLDOWN.get((u.id, watchpins.bare(symbol)), 0) < _ENTRY_COOLDOWN_SECONDS:
            return None   # the broker just refused this symbol: don't hammer it every pass
    semi = (exec_mode == 'semi')
    o = Order(user_id=u.id, symbol=symbol, side=side, qty=qty, entry=entry, stop=stop, target=target,
              status=('awaiting' if semi else 'pending'), order_type=order_type,
              mode=('live' if live else 'paper'), sim=1 if u.sim_enabled else 0, source=source,
              margin_used=margin_used, note=note)
    db.add(o)
    if live and not semi:   # semi waits for the user's Confirm before the broker call
        from .broker_orders import place_live_order, OrderError, BrokerUncertain, BrokerUnavailable
        # The row is COMMITTED before the order is sent, and again right after. If anything fails between
        # the two (crash, DB error, another user's exception later in this pass) there is still a pending
        # row carrying the tag rr<id>, so _sync_live can find the real order instead of the engine placing
        # a second one on the next pass.
        o.exit_sent_at = datetime.utcnow()   # entry SEND time (grace clock for an unconfirmed order)
        db.commit()
        try:
            from . import broker_orders as _bo
            if not _bo.tick_sizes_loaded():
                # Without the symbol master every price is rounded to 0.05, which FYERS rejects for stocks
                # on a larger tick: the entry would fill and its stop could not be placed. Do not enter.
                raise BrokerUnavailable('tick sizes not loaded; live entries are paused')
            o.broker_order_id = place_live_order(app_id, token, symbol=_fy_symbol(symbol), side=side,
                                                 qty=qty, entry=entry, stop=stop, target=target,
                                                 order_type=order_type, bracket=False,  # app-managed legs on fill
                                                 order_tag=f'rr{o.id}')                  # reconcile key
            o.note = (note + f' [LIVE {o.broker_order_id}]')[:255]
        except BrokerUncertain as e:
            # No reply, so the order may exist at the broker. Leave the row PENDING with no broker id:
            # it blocks a duplicate entry, and _sync_live either matches it by tag or expires it.
            o.note = (note + f' [LIVE UNCONFIRMED: {str(e)[:60]}]')[:255]
        except BrokerUnavailable:
            # Definitely NOT sent (circuit open, workers busy, tick sizes missing). This is not a broker
            # rejection: leave no row behind, use no daily slot, start no cooldown. The signal is simply
            # looked at again on a later pass.
            db.delete(o)
            db.commit()
            return None
        except OrderError as e:
            import time as _time
            o.status = 'rejected'
            o.note = (note + f' [LIVE REJECTED: {str(e)[:80]}]')[:255]
            _ENTRY_COOLDOWN[(u.id, watchpins.bare(symbol))] = _time.time()
        db.commit()
    elif semi:   # #1: ping the user on Telegram that a signal is waiting for their Confirm (best-effort)
        db.commit()                     # saved first: a ping must never announce an order that was undone
        try:
            from . import notifications
            notifications.notify_awaiting(
                db, u, symbol=watchpins.bare(symbol), side=side, qty=qty, entry=entry, stop=stop,
                target=target, strategy=('SMC' if source == 'auto_smc' else 'ORB'))
        except Exception:
            pass
    decision_log.ticket_shown(db, u, o, exec_mode, signal, account)   # pure recording; never raises
    return o


_HELD_STATES = ('open', 'pending', 'awaiting')


_BROKER_SNAP_LAG_SECONDS = 10       # a position read taken this soon after an app fill/exit may not show it yet


def _broker_intraday(db: Session, user: User) -> dict | None:
    """The account's INTRADAY positions and P&L at FYERS (manual trades included), for a live user with today's
    login: broker_orders.broker_pnl_snapshot - ONE positions read per account per ~45 s, shared across pods,
    dropped early when the order socket reports an order on the account. None for paper/sim or when unreadable."""
    if not _is_live(user):
        return None
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return None
    try:
        from . import broker_orders
        return broker_orders.broker_pnl_snapshot(app_id, token)
    except Exception:
        return None


def _snap_taken_at(snap: dict) -> datetime:
    """When a broker snapshot was taken, on the SAME clock as the rows' datetime.utcnow() stamps. The snapshot carries
    a time.time() stamp; only its AGE is taken from that clock, so the comparison never mixes the two clocks."""
    import time as _t
    from datetime import timedelta as _td
    return datetime.utcnow() - _td(seconds=max(0.0, _t.time() - float(snap.get('ts'))))


def _manual_positions(db: Session, user: User, snap: dict | None = None) -> dict:
    """{bare symbol: shares} of INTRADAY positions at FYERS that are not the app's own (+ long, - short): the
    broker's net quantity minus the app's open live quantity in that stock. A stock whose app entry is still in
    flight, or whose app fill/exit is newer than the positions read, is left out (the read may not show it
    yet). Live only; {} when the broker can't be read."""
    from datetime import timedelta as _td
    snap = snap if snap is not None else _broker_intraday(db, user)
    if not snap:
        return {}
    eq_net = snap.get('eq_net')
    if eq_net is None:
        return {}                     # an older cached snapshot without the cash-equity view: unknown
    try:
        taken = _snap_taken_at(snap) - _td(seconds=_BROKER_SNAP_LAG_SECONDS)
    except (TypeError, ValueError):
        return {}
    from datetime import timezone as _tz
    from radar.utils import IST, now_ist
    today = now_ist().date()
    day0 = datetime(today.year, today.month, today.day, tzinfo=IST).astimezone(_tz.utc).replace(tzinfo=None)
    app: dict = {}
    unsure: set = set()
    for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                    Order.status.in_(('open', 'pending', 'closed')),
                                    (Order.status != 'closed') | (Order.closed_at >= day0)).all():
        sym = watchpins.bare(o.symbol)
        if o.status == 'closed':
            if o.closed_at and o.closed_at > taken:
                unsure.add(sym)
            continue
        if o.status == 'pending' and _orb_limit(o) and not o.filled_at and not o.exit_order_id \
                and o.id in _ORB_UNFILLED_SEEN:
            # A RESTING ORB limit the latest order-book read showed working with no fill: not "in flight" - a hand
            # position beside it must be seen (counted, its limit cancelled, then adopted). A fill of the limit
            # newer than that book read can only make this pass over-count the hand shares; the next book read
            # shows the fill (the stamp goes), and nothing is adopted while the limit row is pending
            # (_cancel_orb_limits_beside_hand), so such a fill is never taken for the owner's shares.
            continue
        if o.status == 'pending' or (o.filled_at and o.filled_at > taken) or o.exit_order_id:
            unsure.add(sym)           # entry or exit in flight, or newer than the read
        if o.status == 'open':
            app[sym] = app.get(sym, 0) + _remaining(o) * (1 if o.side == 'LONG' else -1)
    out = {}
    for sym, net in eq_net.items():
        if sym in unsure:
            continue
        a = app.get(sym, 0)
        if a and (net == 0 or (net > 0) == (a > 0)) and abs(net) <= abs(a):
            continue                  # less than the app holds (or flat): a stop/target fill not synced yet explains it
        m = int(net) - a
        if m:
            out[sym] = m
    return out


def _fyers_held(db: Session, user: User) -> set:
    """Bare symbols of open live rows the platform adopted from FYERS (source 'fyers')."""
    return {watchpins.bare(o.symbol) for o in db.query(Order).filter(
        Order.user_id == user.id, Order.mode == 'live', Order.source == 'fyers', Order.status == 'open').all()}


def _broker_day_pnl(db: Session, user: User) -> float | None:
    """Today's INTRADAY P&L of the WHOLE FYERS account (app and manual trades): realised + unrealised from the
    broker's own positions. None when it can't be read."""
    snap = _broker_intraday(db, user)
    if not snap:
        return None
    try:
        return float(snap['eq_total']) if 'eq_total' in snap else None   # cash-equity intraday only
    except (TypeError, ValueError):
        return None


def _slots_left(db: Session, user: User, sdata: dict, cfg: dict, mode: str | None = None):
    """How many more positions the user's 'max open positions' allows right now, counting every order of the
    app (auto, or placed from the app's form) that is open, pending or awaiting confirmation in the book being
    traded, plus the positions held in FYERS outside the app. None when no limit is set."""
    n = int(sdata.get('max_concurrent_positions', cfg.get('max_concurrent_positions', 0)) or 0)
    if n <= 0:
        return None
    bmode, bsim = _book(user, mode)
    held = db.query(Order).filter(Order.user_id == user.id, Order.source.in_(_APP_SOURCES),
                                  Order.sim == bsim, Order.mode == bmode,
                                  Order.status.in_(_HELD_STATES)).count()
    held += len(_manual_positions(db, user))          # owner: manual intraday positions count too (live)
    held += len(_fyers_held(db, user))                # ...also once adopted as platform rows (one book)
    return max(0, n - held)


def _no_slot(bag, uid, strategy, sym, side, sdata, cfg) -> None:
    n = int(sdata.get('max_concurrent_positions', cfg.get('max_concurrent_positions', 0)) or 0)
    _verdict(bag, uid, strategy, sym, side, 'account',
             f'Your limit of {n} open positions is reached (counting orders still being filled).')


def _account_gate(db: Session, user: User, sdata: dict, cfg: dict, capital: float, pm: dict, *,
                  for_confirm: bool = False, mode: str | None = None):
    """Gather account state from the DB and apply `_account_decision`. Returns (block, reason, flatten).

    Only the book being traded counts (`_book`: never practice-simulation rows against a real account, never
    the other mode's rows), as in `_day_pnl`.
    `for_confirm`: the check made when the user taps Confirm on a semi ticket. A ticket still waiting for a
    Confirm is not a position and not a trade yet, so there it uses no position slot and is not a trade of the
    day: with N tickets waiting and a limit of N each can be confirmed in turn, and the next is refused once
    the confirmed (pending/open) ones fill the limit. For the engine's own pass they DO count, so it never
    prepares more tickets than the user could confirm."""
    from radar.utils import now_ist

    def g(k, d=0):
        return sdata.get(k, cfg.get(k, d))
    today = now_ist().date()
    auto_src = ('auto', 'auto_smc')
    bmode, bsim = _book(user, mode)
    mine = (Order.user_id == user.id, Order.sim == bsim, Order.mode == bmode)
    # Positions held or on their way (placed but not filled, or waiting for the user's Confirm) all count:
    # otherwise one pass could place several orders that are still 'pending' and blow through the limit.
    # Orders placed from the app's own form count like the auto ones.
    waiting = () if for_confirm else ('awaiting',)
    open_orders = db.query(Order).filter(*mine, Order.source.in_(_APP_SOURCES),
                                         Order.status.in_(('open', 'pending') + waiting)).all()
    # Trades of the day: orders that ENTERED (filled), plus those still on their way. Never an order the
    # broker rejected, a skipped / withdrawn / expired ticket, or an order cancelled unfilled.
    opened_today = sum(1 for o in db.query(Order).filter(
        *mine, Order.source.in_(auto_src), Order.status.in_(_ENTERED_STATES + ('pending',) + waiting)).all()
        if _ist_date(o.created_at) == today)
    closed_today = sorted((o for o in db.query(Order).filter(*mine, Order.source.in_(auto_src),
                                                             Order.status == 'closed').all()
                           if _ist_date(o.closed_at) == today and o.pnl is not None),
                          key=lambda o: o.closed_at)
    loss_pct = float(g('daily_max_loss_pct', 0) or 0)
    if loss_pct <= 0:   # rows saved when 0 meant "off": the kill switch is not optional
        loss_pct = float(cfg.get('daily_max_loss_pct', 0) or 0) or 3.0
    # A GLOBAL halt (config.json) stops everyone: a user's own switch being off must not override it.
    own_halt, global_halt = bool(sdata.get('trading_halted', False)), bool(cfg.get('trading_halted', False))
    block, reason, flatten = _account_decision(
        halted=own_halt or global_halt,
        day_pnl=_day_pnl(db, user, pm, (-(loss_pct / 100.0) * capital) if (capital or 0) > 0 else None)
        if loss_pct > 0 else 0.0,
        capital=capital or 0.0, loss_pct=loss_pct,
        open_count=len(open_orders) + len(_manual_positions(db, user)) + len(_fyers_held(db, user)),   # manual too
        max_concurrent=int(g('max_concurrent_positions', 0) or 0),
        opened_today=opened_today, max_trades=int(g('max_trades_per_day', 0) or 0),
        recent_pnls=[o.pnl or 0.0 for o in closed_today], pause_after=int(g('consecutive_loss_pause', 0) or 0))
    if block and global_halt and not own_halt and reason.startswith('trading halted'):
        reason = 'trading halted for all accounts by the administrator'
    return block, reason, flatten


def _cancel_live_entry(app_id, token, o: Order) -> None:
    """Ask the broker to cancel a working live ENTRY. The row is NOT changed here: only the order book
    says whether it was cancelled, part-filled or already filled, and _sync_live applies that."""
    from .broker_orders import cancel_live_order, OrderError
    if o.broker_order_id:
        try:
            cancel_live_order(app_id, token, o.broker_order_id)
        except OrderError:
            pass


def _flatten_user_live(db: Session, user: User, reason: str) -> int:
    """Kill switch (daily loss): exit every open LIVE position of the user and cancel every working LIVE
    entry AT THE BROKER (every source: auto, the app's form, taken over from FYERS). Rows close only when the
    broker confirms the fill (with the real price, so the day's loss stays on the books and the kill switch
    stays tripped). Called every pass while the breach lasts, so anything that failed is retried."""
    rows = (db.query(Order).filter(Order.user_id == user.id, Order.sim == 0,
                                   Order.status.in_(('open', 'pending')), Order.mode == 'live').all())
    if not rows:
        return 0
    app_id, token = _live_creds(db, user)
    n = 0
    shared = _PassReads(app_id, token)                 # one order-book + positions read per pass for all its rows
    for o in rows:
        if o.status == 'open':
            if o.exit_order_id:
                continue
            bk, ps = shared.get() if (app_id and token and _row_book(o)) else (None, None)
            if _exit_live(db, user, app_id, token, o, 'killswitch', bk, ps):
                n += 1
        elif app_id and token:
            _cancel_live_entry(app_id, token, o)
    return n


_NO_PRICE_NOTE = ' [no price at exit: booked flat at the entry fill]'


def _paper_exit_price(o: Order, px, slip):
    """(exit price, stop-capped?, no price?) for a paper position closed at market NOW (square-off, loss-limit
    flatten, end of a practice session). With a price: that price, slipped, never worse than the stop. With NO
    price for the stock (feed gap): the entry fill, flat - never the target, which would book a full winner
    nobody made."""
    if not px:
        return (o.fill_price if o.fill_price is not None else o.entry), False, True
    px, capped = _exit_capped_at_stop(o, _apply_slippage(px, o.side, slip, 'exit'))
    return px, capped, False


def _flatten_user_auto(db: Session, user: User, pm: dict, cfg: dict, reason: str) -> int:
    """Kill-switch flatten: market-close every open position of the user in the book whose loss tripped the
    limit + cancel their pending orders (every source, not only the auto ones) — PAPER simulated here, LIVE
    closed at the broker via _flatten_user_live (B3)."""
    slip = cfg.get('paper_slippage_bps', 0)
    n = 0
    # Flatten ONLY the book whose loss tripped the limit (_day_pnl measures the active mode): a paper loss
    # must never market-exit real positions.
    if getattr(user, 'trading_mode', 'paper') == 'live' and not user.sim_enabled:
        return _flatten_user_live(db, user, reason)
    for o in db.query(Order).filter(Order.user_id == user.id, Order.sim == 0,
                                    Order.status.in_(('open', 'pending')), Order.mode == 'paper').all():
        if o.status == 'pending':
            o.status, o.closed_at = 'cancelled', datetime.utcnow()
            o.note = f'Kill-switch: {reason}'
        else:
            px, _, blind = _paper_exit_price(o, pm.get(watchpins.bare(o.symbol)), slip)
            mark_closed(o, px, note=f'Kill-switch flatten: {reason}' + (_NO_PRICE_NOTE if blind else ''),
                        reason='killswitch')
        n += 1
    return n


def _orb_reversal_exits(db: Session, u: User, rows: list, open_auto: dict, price_map: dict, cfg: dict,
                        trigger: str, fresh_sec: int) -> set:
    """EXIT an open ORB position on an opposite (reversal) signal on the same stock. Returns the bare symbols
    an exit was made (paper) or started (live) for.

    This runs BEFORE anything that stops NEW entries for the user - a full book, the trades-per-day limit,
    three losers in a row, Stop trading, an unreadable broker login, ORB set to manual: none of those is a
    reason to keep a position the strategy says to leave. It opens nothing. The signal must be one the engine
    would act on (the user's trigger; a CONFIRMED only when official and fresh), exactly as for an entry."""
    done: set = set()
    creds = None
    for r in rows:
        state = r.get('state')
        if trigger == 'CONFIRMED':
            if state not in ('CONFIRMED', 'RETEST_READY'):
                continue
            if state == 'CONFIRMED':
                age = r.get('signal_age_sec')
                if r.get('provisional') or age is None or age > fresh_sec:
                    continue
        elif state != 'RETEST_READY':
            continue
        side = r.get('side')
        sym = watchpins.bare(r.get('symbol') or '')
        entry, stop = r.get('entry'), r.get('stop')
        if not sym or side not in ('LONG', 'SHORT') or not entry or not stop or sym in done:
            continue
        pos = open_auto.get(sym)
        if pos is None or pos.side == side:
            continue
        if pos.mode == 'live':
            # LIVE: the exit is a real order; the row closes when the broker confirms the fill. Practice
            # simulation never sends one (its signals are not the market's): no credentials there.
            if creds is None:
                creds = (None, None) if u.sim_enabled else _live_creds(db, u)
            if not pos.exit_order_id and _exit_live(db, u, creds[0], creds[1], pos, 'reversal'):
                done.add(sym)
        else:
            px = price_map.get(sym) or entry
            px = _apply_slippage(px, pos.side, cfg.get('paper_slippage_bps', 0), 'exit')
            px, _ = _exit_capped_at_stop(pos, px)   # never realise worse than the protective stop
            mark_closed(pos, px, note='Auto exit — opposite (reversal) signal on the stock.', reason='reversal')
            done.add(sym)
    return done


def _auto_trade(db: Session) -> int:
    """Per-user ORB auto trading - real orders for a live account, paper otherwise (the user's trading_mode);
    prepared as a ticket to confirm in semi mode, nothing in manual mode (orb_exec_mode). For each user,
    off their live feed:
      - EXIT an open ORB position the moment an opposite (reversal) signal appears on the same stock
        (_orb_reversal_exits) - first, and whatever blocks new entries. (Stop exits are handled by
        process_paper / the live sync the same tick; the session-end square-off is the final safety net.)
      - ENTER on a fresh signal, sized by their risk, at the signal status the user's trigger names:
        RETEST_READY (default, double-confirmed) or CONFIRMED (the earlier, aggressive trigger — fires on
        the breakout itself, official + fresh only). One position per stock at a time, at most
        `max_trades_per_symbol` entries per stock per day, never a stock that hit its stop today.
    Returns the number of entries + exits made."""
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
    bag: dict = {}                 # P3: why each signal was / was not traded this pass
    _load_verdicts(db, today)
    for u in users:
        if _pass_must_stop():
            break                          # lease lost / shutting down: no new entries from this process
        # Each user on their own: the users before this one are saved first, so an error in this user's
        # pass is undone without touching anyone else's entries, and the users after still get theirs.
        db.commit()
        try:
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
            auto_ok = _auto_universe(rows, cfg)   # the most heavily traded names of today's scan
            # Open ORB positions of the book the user trades now (live for a live account, paper otherwise; the
            # practice rows only in practice): a practice signal never closes a real row, and a live account's
            # leftover paper row is not touched.
            rbmode, rbsim = _book(u)
            open_auto = {watchpins.bare(o.symbol): o for o in db.query(Order)
                         .filter_by(user_id=u.id, source='auto', status='open', sim=rbsim, mode=rbmode).all()}
            declined = _declined_today(db, u, 'auto')      # skipped / withdrawn tickets: not offered again
            sdata = user_settings(u.settings.data if u.settings else None)
            orb_mode = _exec_mode(u, sdata, cfg, 'orb')
            # Which signal status this user wants to auto-enter on. RETEST_READY (default) = the safer
            # double-confirmation; CONFIRMED = the aggressive, earlier trigger (fires on the breakout
            # itself, so stocks that never retest still trade).
            trigger = str(sdata.get('auto_trade_trigger',
                          cfg.get('auto_trade_trigger', 'RETEST_READY')) or 'RETEST_READY').upper()
            if trigger not in ('RETEST_READY', 'CONFIRMED'):
                trigger = 'RETEST_READY'
            # Reversal exits FIRST: nothing below that stops NEW entries (manual mode, an unreadable broker
            # login, a full book, the day's trade limit, losers in a row, Stop trading) may skip them.
            exited = _orb_reversal_exits(db, u, rows, open_auto, price_map, cfg, trigger, fresh_sec)
            if exited:
                changed += len(exited)
                db.commit()            # saved now: an error further down this user's pass must not undo an exit
            if orb_mode == 'manual':
                _verdict_all(bag, u.id, 'orb', _orb_signal_rows(rows, 'CONFIRMED'), 'manual',
                             'ORB is set to manual in your settings, so the engine places no ORB trades.')
                continue   # user trades ORB manually — the engine doesn't generate ORB orders
            hours_why = _entry_hours_why(sdata, cfg, sim=bool(u.sim_enabled))   # which rule, in words (or None)
            entries_off = hours_why is not None
            capital = _trading_capital(db, u, sdata, cfg)        # today's intraday slice (server/capital.py)
            no_figure = capital is None       # no NEW entries without it (reversal exits already ran above)
            capital = capital or 0.0
            risk_pct = float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0)
            capital_eff = _effective_capital(db, u, capital, sdata, cfg)   # + today's realised P&L
            max_risk = capital_eff * risk_pct / 100 if (capital_eff and risk_pct) else 0
            # Parity gates (real-money replica). Sim is accelerated practice — real buying power is
            # irrelevant there, so it bypasses the margin gate and keeps flowing.
            if u.sim_enabled:
                app_id = token = None
                committed, blocked_manual, gate_on = 0.0, set(), False
            else:
                ctx = _parity_ctx(db, u, cfg)
                if ctx is None:
                    _verdict_all(bag, u.id, 'orb', _orb_signal_rows(rows, trigger), 'no_broker',
                                 'Your broker login is not available, so margin cannot be checked and no '
                                 'new trade is placed.')
                    continue   # margin gate on but can't read broker -> skip this user's real auto entries
                app_id, token, committed, blocked_manual = ctx
                gate_on = True
            margin_cap = _live_margin_cap(u, sdata, cfg, app_id, token)   # point 3: cap cumulative margin blocked (live)
            # The book this pass writes to (the same test _place_auto_order makes). Limits, the held set and
            # the day's counts look at THIS book only: never practice rows, never the other mode's rows.
            bmode, bsim = _book(u, 'live' if (_is_live(u) and app_id and token) else 'paper')
            # One position per stock: every open / working / awaiting row of the user in this book holds
            # its stock, whoever opened it (ORB, SMC, the app's order form, or taken over from FYERS).
            held_rows = db.query(Order).filter(Order.user_id == u.id, Order.sim == bsim, Order.mode == bmode,
                                               Order.status.in_(_HELD_STATES)).all()
            # Unfilled ORB limit tickets by stock (replace-don't-stack: a newer ticket with another entry/stop replaces it)
            orb_resting = {watchpins.bare(o.symbol): o for o in held_rows
                           if o.source == 'auto' and o.status in ('pending', 'awaiting') and _orb_limit(o)
                           and not o.filled_at}
            pending_auto = {watchpins.bare(o.symbol) for o in held_rows
                            if o.source == 'auto' and o.status in ('pending', 'awaiting')}
            held_other = {watchpins.bare(o.symbol) for o in held_rows
                          if o.source != 'auto' or (o.status == 'open' and watchpins.bare(o.symbol) not in open_auto)}
            # Don't re-enter a symbol that already took a STOP (~ -1R) today — the GROWW case: ORB entered,
            # stopped out, then re-entered the SAME setup (identical 225.6->226.17) and stopped again, two
            # -1.25R losers. Mirrors the SMC block (smc_block_reentry_after_stop). Config-gated (default on).
            # Sim re-enters freely so trades keep flowing while watching.
            stopped_today: set[str] = set()
            if not u.sim_enabled and bool(cfg.get('orb_block_reentry_after_stop', True)):
                for so in (db.query(Order)
                           .filter(Order.user_id == u.id, Order.source.in_(('auto', 'auto_smc')),
                                   Order.sim == bsim, Order.mode == bmode, Order.status == 'closed').all()):
                    if (so.result_r is not None and so.result_r <= -0.9
                            and so.closed_at and so.closed_at.date() == now_ist().date()):
                        stopped_today.add(watchpins.bare(so.symbol))
            # Account-level safety net (kill-switch + portfolio caps): blocks all NEW entries for this user.
            # (config.json ships them ON: loss limit 3%, 5 positions, 30 trades/day, pause after 3 losers.)
            blocked, block_reason, flatten = _account_gate(db, u, sdata, cfg, capital, price_map, mode=bmode)
            # (the flatten itself is done once per pass by _loss_guard; here the breach only blocks new entries)
            if blocked:
                _verdict_all(bag, u.id, 'orb', _orb_signal_rows(rows, trigger), 'account',
                             f'New trades are blocked for your account: {block_reason or "account limit reached"}.')
                continue
            cap_eff = capital_eff   # ORB sizes and funds against the user's full capital
            slots = _slots_left(db, u, sdata, cfg, mode=bmode)   # re-checked per order: the gate above runs once per pass
            if slots is not None and exited:
                # A position closed by a reversal exit in THIS pass still uses its slot for this pass: a book
                # that was full when the pass began opens nothing in it (the slot is free from the next pass).
                slots = max(0, slots - sum(1 for s_ in exited if open_auto[s_].status == 'closed'))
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
                    _verdict(bag, u.id, 'orb', sym, side, 'no_levels',
                             'The signal has no entry and stop to trade from.')
                    continue
                pos = open_auto.get(sym)
                if pos is not None:
                    _verdict(bag, u.id, 'orb', sym, side, 'in_position', 'Already in a position on this stock.')
                    # Existing position + a new signal on the same stock. Opposite side = reversal: the exit
                    # was made by _orb_reversal_exits above (the position stays in `open_auto` for this pass,
                    # so the other side is not entered in the same pass). Same side = already in.
                    continue
                if no_figure:
                    _verdict(bag, u.id, 'orb', sym, side, 'no_broker', _NO_FIGURE_WHY(u))
                    continue
                if r.get('provisional') and orb_mode == 'auto':
                    # Owner's decision 2026-12-16: AUTO enters only once FYERS's official candle has confirmed the
                    # signal (~15-20 s after the bar). A provisional retest can be overturned (GLENMARK 09:35:
                    # R:R 1.25 on the live bar, 0.33 on the official one). Semi tickets are still prepared early,
                    # but Confirm waits for the same check (_signal_still_valid).
                    _verdict(bag, u.id, 'orb', sym, side, 'awaiting_official',
                             "Waiting for FYERS's official candle to confirm this signal (a few seconds).")
                    continue
                if entries_off:
                    # Entry hours: before the open, ORB's midday no-entry window, or at/after `new_trade_cutoff`
                    # (default 14:30). Only fresh entries are blocked - exits and the square-off are unaffected.
                    _verdict(bag, u.id, 'orb', sym, side, 'entry_hours', hours_why)
                    continue
                # A signal is entered when it appears, not hours later at a price from the past: the same
                # 5-minute window the radar shows ("entry window closed") and the same thing the backtest
                # assumes (entry on the signal bar). Practice simulation runs on an accelerated clock and
                # re-enters by design, so it is exempt. An unknown age (no timestamp) is not blocked.
                if _retest_too_old(r, fresh_sec, sim=bool(u.sim_enabled)):
                    # Only a signal that was otherwise still enterable AND never traded is worth a line: one we
                    # already tried, already traded today, or may not trade anyway was not "skipped for age".
                    if not (_skip_already_logged(u.id, r, today)       # cheap check first: no query once logged
                            or sym in pending_auto or sym in held_other or sym in blocked_manual
                            or sym in stopped_today
                            or (auto_ok is not None and sym not in auto_ok)
                            or _trades_today(db, u.id, sym, today, bmode) > 0):
                        _log_skipped_old(u.id, r, fresh_sec, price_map.get(sym), today)
                    if (u.id, 'orb', sym) not in bag and _VERDICTS_SAVED.get((u.id, today, 'orb', sym)) is None:
                        # only when nothing more specific is on record for this signal (e.g. "not in the list")
                        _verdict(bag, u.id, 'orb', sym, side, 'too_old',
                                 f"The signal is {int((r.get('signal_age_sec') or 0) // 60)} minutes old; a trade is "
                                 f'only opened within {fresh_sec // 60} minutes of the signal.')
                    continue
                # No open ORB position: don't double-enter. Real trading = one position per stock at a time
                # and at most `max_trades_per_symbol` entries per stock per day; the simulation may re-enter
                # each cycle (after the prior position closed) so trades keep flowing while you watch — but
                # NOT after the session has ended.
                if sim_closed:
                    continue
                if (sym, side) in declined and _same_signal(r, declined[(sym, side)]):
                    _verdict(bag, u.id, 'orb', sym, side, 'skipped',
                             'You skipped this signal (or it was withdrawn before you confirmed), so it is not '
                             'offered again. A new signal on this stock later today will be.')
                    continue
                # Replace, don't stack: a resting ORB limit on this stock and side is replaced only when the SIGNAL itself
                # changed (the engine's entry/stop the row was placed from, kept in its note), never because the owner
                # edited the row; and only once the new ticket has passed every gate below (it is placed first).
                replacing = _orb_replaceable(orb_resting.get(sym), side, entry, stop) \
                    if (_orb_limit_rules(cfg) and sym in pending_auto) else None
                rep_status = replacing.status if replacing is not None else None   # as LOADED: the claim below is
                if replacing is not None:                                          # conditional on it (Confirm race)
                    pending_auto.discard(sym)        # judged below as if free; the old row is dropped only on placement
                if sym in pending_auto or sym in blocked_manual or sym in held_other or sym in stopped_today:
                    _verdict(bag, u.id, 'orb', sym, side,
                             'pending' if sym in pending_auto else 'manual_position' if sym in blocked_manual
                             else 'in_position' if sym in held_other else 'stopped_today',
                             'An order for this stock is already waiting.' if sym in pending_auto
                             else 'You already hold this stock from a manual trade.' if sym in blocked_manual
                             else 'Already in a position (or an order is waiting) on this stock.' if sym in held_other
                             else 'This stock already hit its stop today; it is not re-entered the same day.')
                    continue
                if not u.sim_enabled and _trades_today(db, u.id, sym, today, bmode) >= int(sdata.get('max_trades_per_symbol', cfg.get('max_trades_per_symbol', _DEFAULT_MAX_TRADES_PER_SYMBOL)) or _DEFAULT_MAX_TRADES_PER_SYMBOL):
                    _verdict(bag, u.id, 'orb', sym, side, 'max_trades',
                             'The limit of trades per stock per day has been reached for this stock.')
                    continue
                if auto_ok is not None and sym not in auto_ok and not u.sim_enabled:
                    _verdict(bag, u.id, 'orb', sym, side, 'not_in_list',
                             f"Outside today's auto-trade list (the {int(cfg.get('orb_auto_top_n', 0) or 0)} most "
                             'heavily traded stocks in the scan). You can still trade it by hand.')
                    continue   # outside the auto-trade list: the signal still shows on the radar for a manual trade
                # ORB EXIT RULE: no profit target. The signal's target was used only to qualify the setup (the
                # scanner's reward:risk gate); the trade itself ends at its stop or at the close-everything time.
                # Net of costs this beat every fixed-target variant in BOTH halves of the 48-session backtest
                # (tools/backtest_net.py --variant "...:orb_stop_beyond_liquidity=true,hold_to_close=true").
                target = None
                rps = abs(entry - stop)
                risked_qty = int(floor(max_risk / rps)) if (max_risk and rps) else 0
                qty = _cap_qty(risked_qty, entry, cap_eff, cfg)   # don't let one tight-stop trade eat the budget
                if qty < 1:
                    _verdict(bag, u.id, 'orb', sym, side, 'size', _size_why(capital_eff, risk_pct, risked_qty))
                    continue
                if slots is not None and slots + (1 if replacing is not None else 0) <= 0:
                    _no_slot(bag, u.id, 'orb', sym, side, sdata, cfg)
                    continue
                margin_used = None
                if gate_on:
                    gate_why: dict = {}
                    margin_used = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                              fy_symbol=_fy_symbol(r.get('symbol')), qty=qty, entry=entry,
                                              turnover_cr=r.get('turnover_cr'),
                                              committed=committed - float((replacing.margin_used or 0)
                                                                          if replacing is not None else 0),
                                              paper_capital=cap_eff, margin_cap=margin_cap, broker_avail=_is_live(u),
                                              why=gate_why)
                    if margin_used is None:
                        _verdict(bag, u.id, 'orb', sym, side, *_gate_refusal(cfg, gate_why))
                        continue   # not fundable / no intraday leverage / too illiquid / margin unreadable -> skip
                if _pass_must_stop():
                    break                      # lease lost mid-pass: nothing more is sent (or cancelled) from here
                if replacing is not None and replacing.mode == 'live' and rep_status == 'pending':
                    # Live working order (every gate passed above, margin included): cancelled at FYERS first; the new
                    # ticket is placed on a later pass once the book shows the old one gone (a fill that raced the
                    # cancel is booked with its own stop).
                    _cancel_orb_limit_live(db, u, replacing, 'replaced by a newer ORB signal')
                    _verdict(bag, u.id, 'orb', sym, side, 'pending',
                             'Replacing the waiting order for this stock with the newer signal.')
                    continue
                if replacing is not None:
                    # CLAIM the old (paper / unconfirmed) row first, conditional on the status it was loaded with. A
                    # Confirm that claimed it meanwhile (awaiting -> pending) wins: nothing is replaced. Once claimed
                    # here, a Confirm finds it cancelled and refuses - the two can never both win.
                    if not _claim_orb_row(db, replacing, rep_status):
                        _verdict(bag, u.id, 'orb', sym, side, 'pending',
                                 'The waiting ticket for this stock was confirmed meanwhile; it is kept.')
                        continue
                if gate_on:
                    committed += margin_used
                try:
                    o = _place_auto_order(db, u, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                          target=target, order_type=_orb_order_type(cfg), source='auto',
                                          margin_used=margin_used,
                                          note=f'Auto trade — algo {state} ({today}). ' + _orb_sig_tag(entry, stop),
                                          sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=orb_mode,
                                          signal=r, account={'slots_left': slots, 'committed_margin': committed})
                except Exception:
                    if replacing is not None:
                        db.rollback()
                        _unclaim_orb_row(db, replacing, rep_status)   # never leave the stock with neither ticket
                    raise
                if replacing is not None and o is not None and o.status != 'rejected':
                    # Belt and braces: re-read the old row. A real Confirm can no longer claim it (it needs 'awaiting'),
                    # but if ANYTHING took it out of the claimed state meanwhile, the old one stands and the NEW one is
                    # withdrawn - never two orders for one stock.
                    db.refresh(replacing)
                    if not (replacing.status == 'cancelled' and replacing.exit_reason == 'replaced'):
                        if o.mode == 'live' and o.status == 'pending':
                            _cancel_orb_limit_live(db, u, o, 'duplicate of a confirmed ORB ticket')
                        else:
                            _cancel_orb_row(db, o, 'duplicate of a confirmed ORB ticket', 'replaced')
                        _verdict(bag, u.id, 'orb', sym, side, 'pending',
                                 'The waiting ticket for this stock was confirmed meanwhile; it is kept.')
                        continue
                if replacing is not None:
                    if o is not None and o.status != 'rejected':
                        committed -= float(replacing.margin_used or 0)
                        if slots is not None:
                            slots += 1                   # its slot (working or awaiting) is free again
                    else:
                        _unclaim_orb_row(db, replacing, rep_status)   # the new one did not go in: the old one stands
                if o is not None and o.status != 'rejected':
                    pending_auto.add(sym)
                    if slots is not None:
                        slots -= 1
                    changed += 1
                    _verdict(bag, u.id, 'orb', sym, side, 'placed' if o.status != 'awaiting' else 'awaiting',
                             'Trade placed.' if o.status != 'awaiting' else 'Waiting for you to confirm the trade.')
                else:
                    _verdict(bag, u.id, 'orb', sym, side, 'not_placed', _not_placed_why(u, sym, o))
        except Exception as e:
            db.rollback()
            print(f'[order-engine] ORB entries skipped for user {u.id}: {type(e).__name__}: {e}')
    if changed:
        db.commit()
    _save_verdicts(db, today, bag)
    return changed


_SMC_ACCOUNT_VERDICTS: dict = {}   # (user id, IST day, code, reason) -> True once recorded without setups at hand


def _smc_verdict_all(bag, db: Session, u: User, code: str, reason: str, opps: list | None = None) -> None:
    """Record one account-level verdict ("outside entry hours", "trading halted", "broker login missing", ...)
    for every SMC setup that carries a tradeable plan (side, entry, stop), as the ORB pass does for its
    signals - so the card never keeps showing an earlier verdict that is no longer the reason. A stock the
    user is in (or has an order / ticket waiting in) keeps what was said about that trade. Recording only:
    never raises.

    Cost: when the caller has no setups at hand (`opps` None) the SMC radar is read to find them - at most ONCE
    per user, day and reason (_SMC_ACCOUNT_VERDICTS), and only during market hours - so this never adds a radar
    read to every pass (the pass also runs the square-off; it must not be slowed by notes)."""
    try:
        if opps is None:
            import re as _re
            from radar.utils import now_ist
            now = now_ist()
            if not ('09:00' <= now.strftime('%H:%M') < '15:31'):
                return                     # nobody is looking at setups overnight: no radar read for a note
            key = (u.id, now.date().isoformat(), code, _re.sub(r' \(it is \d\d:\d\d\)', '', reason))
            if key in _SMC_ACCOUNT_VERDICTS:
                return                     # already said today: the card keeps it
            if _SMC_ACCOUNT_VERDICTS and next(iter(_SMC_ACCOUNT_VERDICTS))[1] != key[1]:
                _SMC_ACCOUNT_VERDICTS.clear()          # a new day
            _SMC_ACCOUNT_VERDICTS[key] = True
            opps = scanners.smc_state(db, u).get('opportunities') or []
        setups = [o for o in opps if (o.get('trade') or {}).get('side') in ('LONG', 'SHORT')
                  and (o.get('trade') or {}).get('entry') and (o.get('trade') or {}).get('stop')]
        if not setups:
            return
        busy = {watchpins.bare(x.symbol) for x in db.query(Order).filter(
            Order.user_id == u.id, Order.status.in_(_HELD_STATES)).all()}
        _verdict_all(bag, u.id, 'smc', [o for o in setups if watchpins.bare(o.get('symbol') or '') not in busy],
                     code, reason)
    except Exception:
        pass


def _auto_trade_smc(db: Session) -> int:
    """Per-user auto trading on SMC opportunities — separate from the ORB auto-trade, and entry-only.
    For each user whose smc_exec_mode is semi or auto (missing = manual: nothing), enter a setup the scanner
    marks as a trigger (a fresh order-block tap; or, with use_level_engine off, score >= the minimum) whose
    net R:R clears `smc_min_net_reward_risk` and that follows today's break of structure in its direction.
    Sized by the user's SMC risk; one position per stock at a time and `max_trades_per_symbol` entries per
    stock per day, both shared with ORB. Real vs paper per the user's trading_mode. Stop/target exits and the
    session square-off run through the same machinery (paper via process_paper, live via _sync_live /
    _square_off_live). Returns the number of entries made."""
    from radar.utils import load_config, now_ist
    users = db.query(User).all()   # auto is gated per-strategy by exec_mode (manual=skip) + trading_mode
    if not users:
        return 0
    cfg = load_config()
    today = now_ist().date().isoformat()
    # SMC keeps its OWN minimum: min_net_reward_risk was lowered for ORB on a study of ORB trades only.
    min_rr = float(cfg.get('smc_min_net_reward_risk', 2.0) or 2.0)
    changed = 0
    bag: dict = {}                 # P3: why each SMC setup was / was not traded this pass
    for u in users:
        if _pass_must_stop():
            break                          # lease lost / shutting down: no new entries from this process
        # Each user on their own: the users before this one are saved first, so an error in this user's
        # pass is undone without touching anyone else's entries, and the users after still get theirs.
        db.commit()
        try:
            sdata = user_settings(u.settings.data if u.settings else None)
            smc_mode = _exec_mode(u, sdata, cfg, 'smc')
            if smc_mode == 'manual':
                continue   # user trades SMC manually — the engine doesn't generate SMC orders
            # Entry hours. SMC is entry-only here (stop/target/square-off handle exits), so outside them there
            # is nothing to do for this user but say why:
            #  - pre-open auction (09:00-09:15): no continuous trading, so no tradeable price yet;
            #  - opening-settle: SMC opens no trade before 10:00 (_SMC_OPEN_SETTLE) — the first minutes whipsaw
            #    and fired 7 correlated shorts on the opening candles;
            #  - the session-end entry cutoff (`new_trade_cutoff`, default 14:30).
            hours_why = _entry_hours_why(sdata, cfg, sim=bool(u.sim_enabled), smc=True)
            if hours_why is not None:
                _smc_verdict_all(bag, db, u, 'entry_hours', hours_why)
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
            capital = _trading_capital(db, u, sdata, cfg)        # today's intraday slice (server/capital.py)
            if capital is None:
                _smc_verdict_all(bag, db, u, 'no_broker', _NO_FIGURE_WHY(u))
                continue
            risk_pct = _smc_risk_pct(sdata, cfg)
            capital_eff = _effective_capital(db, u, capital, sdata, cfg)   # + today's realised P&L
            max_risk = capital_eff * risk_pct / 100 if (capital_eff and risk_pct) else 0
            if not max_risk:
                _smc_verdict_all(bag, db, u, 'size', _size_why(capital_eff, risk_pct, 0))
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
                prev_tgt: dict = {}           # their targets before the re-aim (restored if the broker refuses)
                for p in (db.query(Order).filter(Order.user_id == u.id, Order.source == 'auto_smc',
                                                  Order.status == 'open').all()):
                    if getattr(p, 'target_locked', 0):
                        continue   # the user set this target by hand — never auto-override it
                    o = opp_by.get(watchpins.bare(p.symbol))
                    ref = p.fill_price if p.fill_price is not None else p.entry
                    nt = _smc_dyn_target(o, p.side, ref) if (o and ref) else None
                    if nt and p.stop and min_rr_dyn:
                        nt = _floor_dyn_target(ref, p.stop, p.side, nt, min_rr_dyn)
                    if nt and p.target != nt and (
                            (p.side == 'LONG' and nt > ref) or (p.side == 'SHORT' and nt < ref)):
                        prev_tgt[p.id] = p.target
                        p.target = nt
                        tgt_changed = True
                        if p.mode == 'live' and p.target_order_id and not u.sim_enabled:
                            live_mods.append(p)
                if tgt_changed:
                    db.commit()
                # A DB-only target change leaves a LIVE position with its OLD target leg still working at the
                # broker — so the dynamic target would do nothing for real money. Move the real leg too (#6).
                if live_mods:
                    _modify_live_targets(db, u, live_mods, prev_tgt)
            declined_smc = _declined_today(db, u, 'auto_smc')   # skipped / withdrawn SMC tickets: not again today
            # Parity gates (shared with ORB). Sim bypasses the real-margin gate.
            if u.sim_enabled:
                app_id = token = None
                committed, blocked_manual, gate_on = 0.0, set(), False
            else:
                ctx = _parity_ctx(db, u, cfg)
                if ctx is None:
                    _smc_verdict_all(bag, db, u, 'no_broker', 'Your broker login is not available, so margin '
                                     'cannot be checked and no new trade is placed.', opps)
                    continue
                app_id, token, committed, blocked_manual = ctx
                gate_on = True
            margin_cap = _live_margin_cap(u, sdata, cfg, app_id, token)   # point 3: cap cumulative margin blocked (live)
            # The book this pass writes to (as in the ORB pass): limits, the held set and the day's counts look
            # at THIS book only - never practice rows, never the other mode's rows.
            bmode, bsim = _book(u, 'live' if (_is_live(u) and app_id and token) else 'paper')
            # One position per stock: every open / working / awaiting row of the user in this book holds its
            # stock, whoever opened it (either auto strategy, the app's order form, or taken over from FYERS).
            held = {watchpins.bare(o.symbol) for o in db.query(Order)
                    .filter(Order.user_id == u.id, Order.sim == bsim, Order.mode == bmode,
                            Order.status.in_(_HELD_STATES)).all()}
            # Don't re-enter a symbol that already took a STOP (~ -1R) today: the 2026-11-23 run showed
            # repeated same-symbol stop-outs (KALYANKJIL ×4 ≈ -₹7.8k, SOLARINDS ×3, …) were the bulk of the
            # losing bucket. Blocking re-entry after a stop cuts that churn. Config-gated (default on).
            stopped_today: set[str] = set()
            if bool(sdata.get('smc_block_reentry_after_stop', cfg.get('smc_block_reentry_after_stop', True))):
                for so in (db.query(Order)
                           .filter(Order.user_id == u.id, Order.source.in_(('auto', 'auto_smc')),
                                   Order.sim == bsim, Order.mode == bmode, Order.status == 'closed').all()):
                    if (so.result_r is not None and so.result_r <= -0.9
                            and so.closed_at and so.closed_at.date() == now_ist().date()):
                        stopped_today.add(watchpins.bare(so.symbol))
            smc_capital = capital_eff
            # Account-level safety net (same gate as ORB): blocks new SMC entries for this user. The flatten on
            # a daily-loss breach is owned by _loss_guard.
            _pm = _price_map(db, u)
            _blk, _reason, _flat = _account_gate(db, u, sdata, cfg, capital, _pm, mode=bmode)
            if _blk:
                _smc_verdict_all(bag, db, u, 'account',
                                 f'New trades are blocked for your account: {_reason or "account limit reached"}.', opps)
                continue
            # Median daily turnover per stock, from the same scan the ORB radar shows (the SMC opportunity does
            # not carry it): the liquidity cap in _gate_entry needs it. No figure for a stock = no cap, as before.
            turnover_by = {watchpins.bare(r['symbol']): r.get('turnover_cr') for r in (st.get('all') or [])
                           if r.get('symbol') and r.get('turnover_cr')}
            le_on = bool(cfg.get('use_level_engine', False))
            # Cap NEW SMC entries per pass so a noisy open can't fire a burst of correlated trades at once
            # (the 7-shorts-at-09:21 case). Default 2; 0 = unlimited. Existing positions aren't affected.
            new_per_pass = _SMC_MAX_NEW_PER_PASS
            new_this_pass = 0
            live_px = None          # the live price map, read once per user pass when an entry is near
            slots = _slots_left(db, u, sdata, cfg, mode=bmode)   # after ORB's orders this pass, which now count
            for o in opps:
                if new_per_pass and new_this_pass >= new_per_pass and not u.sim_enabled:
                    break   # per-pass entry budget spent; the rest get another look next tick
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
                vsym = watchpins.bare(o.get('symbol') or '')     # P3 verdicts: only for setups with a real trigger
                entry, stop, target, rr = (plan.get('entry'), plan.get('stop'),
                                           plan.get('target'), plan.get('rr'))
                # Let-winners-run: when on, don't cap the position at a fixed target — it rides until the
                # stop or the session square-off (`square_off_time`, 15:00), the way the trader actually exits. The target is
                # still computed above for the R:R shown in the note. Default off (fixed target).
                runner = bool(sdata.get('smc_runner_target', cfg.get('smc_runner_target', False)))
                if side not in ('LONG', 'SHORT') or not entry or not stop or (not target and not runner):
                    continue
                rd_why = _smc_rule_d_why(plan, side, sdata, cfg)
                if rd_why:
                    _verdict(bag, u.id, 'smc', vsym, side, 'rule_d', rd_why)
                    continue   # rule D: only with VWAP and on the first return to the order block
                # The hard 2:1 reward:risk reject throws away otherwise-valid setups and is foreign to how
                # the trader sizes risk. Keep it by default, but allow turning it off (R:R stays visible).
                enforce_rr = bool(sdata.get('smc_enforce_min_rr', cfg.get('smc_enforce_min_rr', True)))
                if enforce_rr and (rr is None or rr < min_rr):
                    _verdict(bag, u.id, 'smc', vsym, side, 'reward_risk',
                             f'Reward-to-risk is below the minimum of {min_rr:g}.')
                    continue   # fails the 2:1 net reward:risk gate
                stale_why = None if u.sim_enabled else _smc_price_stale(o, cfg)
                if stale_why:
                    _verdict(bag, u.id, 'smc', vsym, side, 'stale_price', stale_why)
                    continue   # the plan was priced on a tick that is no longer the market
                # The order goes at MARKET: re-check the ticket at the live price of this moment, not only at the
                # tick the plan was priced on (smc_recheck_rr_at_placement, default ON).
                px_now = None
                if bool(cfg.get('smc_recheck_rr_at_placement', True)):
                    if live_px is None:
                        live_px = _price_map(db, u) if not u.sim_enabled else {}
                    px_now = live_px.get(vsym) or o.get('price') or entry   # entry = the plan's tick price
                    rr_why = _smc_rr_now_why(side, px_now, stop, target, cfg, check_rr=enforce_rr)
                    if rr_why:
                        _verdict(bag, u.id, 'smc', vsym, side, 'reward_risk', rr_why)
                        continue
                if not _smc_after_structure_break(o, side, today, sim=bool(u.sim_enabled)):
                    b = o.get('structure_break') or {}
                    _verdict(bag, u.id, 'smc', vsym, side, 'no_structure_break',
                             f"No break of structure {'upward' if side == 'LONG' else 'downward'} today from "
                             f'{_SMC_BREAK_FROM} on (last break: '
                             + (f"{b.get('type')} {str(b.get('bias') or '').lower()} at {str(b.get('time') or '')[:16].replace('T', ' ')}"
                                if b else 'none') + ').')
                    continue   # no break of structure in this direction today: a level, not yet a trade
                sym = watchpins.bare(o.get('symbol') or '')
                if sym and (sym, side) in declined_smc:
                    _verdict(bag, u.id, 'smc', sym, side, 'skipped',
                             'You skipped this setup today (or it was withdrawn before you confirmed), so it is not '
                             'offered again today.')
                    continue
                if not sym or sym in held or sym in stopped_today or sym in blocked_manual:
                    _verdict(bag, u.id, 'smc', sym, side,
                             'manual_position' if sym in blocked_manual else 'in_position' if sym in held else 'stopped_today',
                             'You already hold this stock from a manual trade.' if sym in blocked_manual
                             else 'Already in a position (or an order is waiting) on this stock.' if sym in held
                             else 'This stock already hit its stop today; it is not re-entered the same day.')
                    continue
                if not u.sim_enabled and _trades_today(db, u.id, sym, today, bmode) >= int(sdata.get('max_trades_per_symbol', cfg.get('max_trades_per_symbol', _DEFAULT_MAX_TRADES_PER_SYMBOL)) or _DEFAULT_MAX_TRADES_PER_SYMBOL):
                    _verdict(bag, u.id, 'smc', sym, side, 'max_trades',
                             'The limit of trades per stock per day has been reached for this stock.')
                    continue
                # Sized from the price the MARKET order really goes at (the live price the R:R was just re-checked
                # at) as well as the plan's entry - the wider of the two risks - so the per-trade risk never exceeds
                # the limit when the price has moved away from the stop since the plan was priced.
                rps = max(abs(entry - stop), abs(float(px_now) - stop) if px_now else 0.0)
                risked_qty = int(floor(max_risk / rps)) if rps else 0
                qty = _cap_qty(risked_qty, max(entry, float(px_now or 0)), smc_capital, cfg)   # notional at the dearer price
                if qty < 1:
                    _verdict(bag, u.id, 'smc', sym, side, 'size', _size_why(capital_eff, risk_pct, risked_qty))
                    continue
                if slots is not None and slots <= 0:
                    _no_slot(bag, u.id, 'smc', sym, side, sdata, cfg)
                    continue
                margin_used = None
                if gate_on:
                    gate_why: dict = {}
                    margin_used = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                              fy_symbol=_fy_symbol(o.get('symbol')), qty=qty, entry=entry,
                                              turnover_cr=o.get('turnover_cr') or turnover_by.get(sym),
                                              committed=committed,
                                              paper_capital=smc_capital, margin_cap=margin_cap, broker_avail=_is_live(u),
                                              why=gate_why)
                    if margin_used is None:
                        _verdict(bag, u.id, 'smc', sym, side, *_gate_refusal(cfg, gate_why))
                        continue
                    committed += margin_used
                if _pass_must_stop():
                    break                      # lease lost mid-pass: nothing more is sent from here
                stop_src = _smc_stop_label(plan, cfg)
                order_target = None if runner else target
                exit_note = 'let-run (stop/square-off)' if runner else f'target {target}'
                smc_order = _place_auto_order(db, u, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                              target=order_target, order_type='market', source='auto_smc',
                                              margin_used=margin_used,
                                              note=f'Auto SMC trade — {side} score {score}, R:R {rr}, {stop_src}, {exit_note} ({today}).',
                                              sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=smc_mode,
                                              signal=o, account={'slots_left': slots, 'committed_margin': committed})
                if smc_order is None or smc_order.status == 'rejected':
                    _verdict(bag, u.id, 'smc', sym, side, 'not_placed', _not_placed_why(u, sym, smc_order))
                    continue   # live refused (no stop) or broker-rejected — don't mark held
                _verdict(bag, u.id, 'smc', sym, side, 'placed' if smc_order.status != 'awaiting' else 'awaiting',
                         'Trade placed.' if smc_order.status != 'awaiting' else 'Waiting for you to confirm the trade.')
                try:   # log the confluence snapshot at entry (training data for the auto-trade path)
                    from . import trade_features
                    if o.get('confluence'):
                        trade_features.record_features(smc_order, {'confluence': o.get('confluence'),
                                                                   'side': side, 'score': score})
                except Exception:
                    pass
                held.add(sym)
                new_this_pass += 1
                if slots is not None:
                    slots -= 1
                changed += 1
        except Exception as e:
            db.rollback()
            print(f'[order-engine] SMC entries skipped for user {u.id}: {type(e).__name__}: {e}')
    if changed:
        db.commit()
    _save_verdicts(db, today, bag)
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
        if _pass_must_stop():
            break                          # lease lost / shutting down: the lease holder squares off
        user = db.get(User, uid)
        if user is None:
            continue
        # Per-user intraday force-flat time (settings override the global default); default 15:00.
        sdata = user_settings(user.settings.data if user.settings else None)
        cutoff = _trading_times(sdata, cfg)[1]   # clamped: never after 15:19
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
                exit_px, capped, blind = _paper_exit_price(o, pm.get(watchpins.bare(o.symbol)), slip)   # market square-off slips
                note = ('Auto square-off — stop enforced (feed gap; SL would have filled at the stop).'
                        if capped else 'Auto square-off at session end (intraday rule).' + (_NO_PRICE_NOTE if blind else ''))
                mark_closed(o, exit_px, note=note, reason='square_off')
            changed += 1
    if changed:
        db.commit()
    return changed


def _square_off_live(db: Session) -> int:
    """B2: actively force-flat every open LIVE position + cancel every working LIVE order (every source) at the
    per-user square-off cutoff (or on feed close) — the app exits AT THE BROKER (square_off_live /
    cancel_live_order), never relying on FYERS MIS auto-square alone (which can't honour our cutoff).
    Mirrors _square_off_paper. Idempotent: re-runs each tick, a closed row is skipped, and a broker
    failure is noted and retried next tick. Realised P&L is reconciled from the broker by _sync_live."""
    from radar.utils import now_ist, load_config
    cfg = load_config()
    orders = (db.query(Order).filter_by(mode='live', sim=0)
              .filter(Order.status.in_(('open', 'pending'))).all())
    now_hhmm = now_ist().strftime('%H:%M')
    by_user: dict[int, list[Order]] = {}
    for o in orders:
        by_user.setdefault(o.user_id, []).append(o)
    # One-book users with nothing open still get their pending intraday entries cancelled at square-off.
    for u in db.query(User).filter(User.trading_mode == 'live').all():
        if u.id not in by_user and not u.sim_enabled and _one_book(u):
            by_user[u.id] = []
    changed = 0
    for uid, uorders in by_user.items():
        if _pass_must_stop():
            break                          # lease lost / shutting down: the lease holder squares off
        # Each user on their own: one user's failure never stops another's square-off (nor the simulation's).
        try:
            changed += _square_off_user(db, uid, uorders, cfg, now_hhmm)
        except Exception as e:
            db.rollback()
            print(f'[order-engine] square-off skipped for user {uid}: {type(e).__name__}: {e}')
    if changed:
        db.commit()
    return changed


def _square_off_user(db: Session, uid: int, uorders: list, cfg: dict, now_hhmm: str) -> int:
    user = db.get(User, uid)
    if user is None:
        return 0
    sdata = user_settings(user.settings.data if user.settings else None)
    cutoff = _trading_times(sdata, cfg)[1]   # clamped: never after 15:19
    try:
        st = scanners.radar_state(db, user)
    except Exception:
        st = {}
    feed_closed = bool(st.get('session_closed')) or 'complete' in (st.get('feed_health') or '').lower()
    if not (now_hhmm >= cutoff or feed_closed):
        return 0
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        if uorders:
            # Can't reach the broker: FYERS' own intraday auto square-off is the only backstop. Say so.
            _alert(db, user, uorders[0], 'squareoff_no_login', 'Square-off time reached but today\'s broker '
                   'login is missing, so open live positions were NOT closed by the app. Close them in the '
                   'FYERS app or log in now.')
        return 0
    # One order-book and one positions read per user per pass, shared by every row it squares off (a one-book drive
    # re-reads FYERS itself right before sizing an exit).
    reads = _PassReads(app_id, token)
    changed = 0
    for o in uorders:
        if o.status == 'open':
            if o.exit_order_id or (o.id not in _ABSORB_MISMATCH
                                   and _mono() - _REDRIVE_AT.get(o.id, -1e9) < _REDRIVE_SECONDS):
                continue
            bk, ps = reads.get()
            if _exit_live(db, user, app_id, token, o, 'square_off', bk, ps):
                changed += 1
        else:
            _cancel_live_entry(app_id, token, o)
    _cancel_square_off_entries(db, user, app_id, token, reads, cutoff)
    return changed


_SQ_ENTRIES: dict = {}          # (user id, IST day) -> the user's pending intraday orders seen when square-off began


_SQ_ENTRY_RUN: dict = {}        # user id -> (IST day, monotonic time of the last run, finished?)


def _cancel_square_off_entries(db: Session, user: User, app_id, token, reads, cutoff: str = _DEFAULT_SQUARE_OFF) -> None:
    """SQUARE-OFF, one book: everything intraday is closed by the owner's rule, so the user's own pending INTRADAY
    orders in stocks the platform does not hold (and FYERS shows no position in) that were working when square-off
    began are cancelled - a fill after the cutoff would only leave a position for FYERS's 15:20 auto square-off. Never
    delivery (CNC/MTF), never app-tagged orders, never on a mid-day loss limit (only this square-off calls it)."""
    from .broker_orders import cancel_live_order, OrderError
    from radar.utils import now_ist
    if not (_is_live(user) and _one_book(user) and _book_hours()):
        return
    day = now_ist().date().isoformat()
    run = _SQ_ENTRY_RUN.get(user.id)
    if run and run[0] == day and (run[2] or _mono() - run[1] < 60):
        return                                         # once a minute after the first run; never again once settled
    _SQ_ENTRY_RUN[user.id] = (day, _mono(), False)
    book, positions = reads.get()
    if book is None or positions is None:
        return
    # Only stocks with an OPEN row are "held" (a stock where the app only has a PENDING entry is not: that entry is
    # cancelled by the square-off's own path).
    held_syms = {watchpins.bare(x.symbol) for x in db.query(Order).filter(
        Order.user_id == user.id, Order.mode == 'live', Order.status == 'open').all()}
    key = (user.id, day)
    for k in [k for k in _SQ_ENTRIES if k[1] != day]:
        _SQ_ENTRIES.pop(k, None)                       # earlier days
    pending = {bid: v for bid, v in book.items()
               if v.get('status') == 'pending' and not _app_tagged(v.get('tag'))
               and str(v.get('product') or 'INTRADAY').upper() in ('INTRADAY', 'CO', 'BO')
               and str(v.get('symbol') or '').startswith('NSE:')
               and watchpins.bare(str(v.get('symbol') or '')) not in held_syms}
    if key not in _SQ_ENTRIES:
        # What was working when square-off began. Taken on the first run today - and if that run is late (an engine
        # restart after the cutoff), only orders FYERS says were placed before the square-off time: an entry the user
        # placed after it on purpose is not touched.
        try:
            hh, mm = (int(x) for x in str(cutoff).split(':')[:2])
            at = now_ist().replace(hour=hh, minute=mm, second=0, microsecond=0)
        except (ValueError, TypeError):
            at = None
        late = at is not None and (now_ist() - at).total_seconds() > 60
        _SQ_ENTRIES[key] = {b for b, v in pending.items() if not late or _placed_before(v, at)}
    seen = _SQ_ENTRIES[key]
    done = []
    for bid, v in pending.items():
        sym = watchpins.bare(str(v.get('symbol') or ''))
        if bid not in seen or int(((positions or {}).get(sym) or {}).get('net_qty') or 0):
            continue                                   # placed later, or FYERS holds a position there (adopted soon)
        try:
            cancel_live_order(app_id, token, bid)
            _OWN_CANCELS.add(bid)
            done.append(f"{sym} {v.get('qty')}@{v.get('limit_price') or v.get('stop_price')}")
        except OrderError:
            pass
    if not done and not [b for b in pending if b in seen] and \
            not any(int((r or {}).get('net_qty') or 0) for s_, r in (positions or {}).items() if s_ not in held_syms):
        _SQ_ENTRY_RUN[user.id] = (day, _mono(), True)  # nothing left to cancel and FYERS flat there: done for today
    if done:
        from types import SimpleNamespace
        _alert(db, user, SimpleNamespace(id=f'sq-entries-{key[0]}-{key[1]}-{len(done)}-{done[0]}'), 'squareoff_entries',
               f'Square-off: your own pending intraday orders in FYERS were cancelled (a fill now would only be '
               f'squared off by FYERS at 15:20): {", ".join(done)}.')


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
                exit_px, _, blind = _paper_exit_price(o, pm.get(watchpins.bare(o.symbol)), slip)
                mark_closed(o, exit_px, note='Sim square-off at session end.' + (_NO_PRICE_NOTE if blind else ''),
                            reason='square_off')
            changed += 1
    if changed:
        db.commit()
    return changed


def _alert_manual_on_breach(db: Session, user: User, reason: str) -> None:
    """Daily loss limit hit on a live account: the app closes ITS positions; manual intraday positions at FYERS
    are left for the user - say so once a day, listing them."""
    if not _is_live(user):
        return
    manual = _manual_positions(db, user)
    if not manual:
        return
    from types import SimpleNamespace
    from radar.utils import now_ist
    held = ', '.join(f"{s} {'+' if q > 0 else ''}{q}" for s, q in sorted(manual.items()))
    if _one_book(user):
        # One book: everything intraday is closed. Positions not yet picked up are adopted within a minute or two
        # and closed by the same limit on the next pass.
        _alert(db, user, SimpleNamespace(id=f'manual-{user.id}-{now_ist().date().isoformat()}'), 'loss_limit_manual',
               f'Daily loss limit hit ({reason}). Closing EVERY intraday position, including those placed in FYERS, '
               f'and opening no new ones today. Still being picked up from FYERS: {held} - they are closed as soon as '
               f'they are confirmed.')
        return
    _alert(db, user, SimpleNamespace(id=f'manual-{user.id}-{now_ist().date().isoformat()}'), 'loss_limit_manual',
           f'Daily loss limit hit ({reason}). The app is closing its own positions and opens no new ones today. '
           f'Your MANUAL intraday positions at FYERS are not touched: {held}. Manage them in the FYERS app.')


def _loss_guard(db: Session, cfg: dict) -> int:
    """The daily loss limit as its own step, for EVERY user holding an open position, every pass. It used to
    run only inside the entry passes, so it never fired for a user on manual mode, after the new-trade
    cutoff, or when the entry code hit an error. One user's failure never skips another's."""
    n = 0
    uids = [uid for (uid,) in db.query(Order.user_id).filter(Order.status.in_(('open', 'pending')),
                                                             Order.sim == 0).distinct()]
    # Live accounts are watched even with no app position: the limit covers manual FYERS trades too.
    uids += [u.id for u in db.query(User).filter(User.trading_mode == 'live').all()
             if not u.sim_enabled and u.id not in uids]
    for uid in uids:
        if _pass_must_stop():
            break                          # lease lost / shutting down: the lease holder flattens, not us
        try:
            u = db.get(User, uid)
            if u is None or u.sim_enabled:
                continue
            sdata = user_settings(u.settings.data if u.settings else None)
            capital = _trading_capital(db, u, sdata, cfg, for_loss_limit=True)
            pm = _price_map(db, u)
            _, reason, flatten = _account_gate(db, u, sdata, cfg, capital, pm)
            if flatten:
                n += _flatten_user_auto(db, u, pm, cfg, reason)      # every live row (one book: FYERS-placed too)
                db.commit()
                _alert_manual_on_breach(db, u, reason)
        except Exception as e:
            db.rollback()
            print(f'[order-engine] loss guard skipped user {uid}: {type(e).__name__}: {e}')
    return n


_BOOK_ONLY_AT: dict = {}
_BOOK_ONLY_SECONDS = 15


def _book_only_passes(db: Session, busy: set) -> None:
    """One book: a live account with no platform row still needs its FYERS positions picked up (adopted,
    protected, squared off). At most one order-book read per account every 15 s; market hours only."""
    import time
    from radar.utils import is_market_day, now_ist
    now = now_ist()
    if not is_market_day(now.date()) or not ('09:15' <= now.strftime('%H:%M') < '15:31'):
        return
    for u in db.query(User).filter(User.trading_mode == 'live').all():
        if _pass_must_stop():
            break                          # lease lost / shutting down: no adoption, legs or square-off from us
        if u.sim_enabled or u.id in busy or time.monotonic() - _BOOK_ONLY_AT.get(u.id, -1e9) < _BOOK_ONLY_SECONDS:
            continue
        if not _one_book(u):
            continue                                    # two-way sync off for this user: nothing of theirs to pick up
        _BOOK_ONLY_AT[u.id] = time.monotonic()
        try:
            _sync_live(db, u, [])
            db.commit()
        except Exception as e:
            db.rollback()
            print(f'[order-engine] book pass skipped (user {u.id}): {type(e).__name__}: {e}')


_SQ_STEP_ALERT_AT: dict = {}          # square-off step name -> monotonic time its failure was last alerted


def _square_off_all(db: Session) -> int:
    """The end-of-pass square-off steps, EACH on its own: an exception in one (paper, the practice simulation) never
    skips another - above all the LIVE square-off. A failure is rolled back, logged and alerted (at most every 10
    minutes per step); the step runs again on the next pass."""
    n = 0
    for name, step in (('paper', _square_off_paper), ('live', _square_off_live), ('simulation', _square_off_sim)):
        try:
            n += step(db) or 0
        except Exception as e:
            db.rollback()
            print(f'[order-engine] {name} square-off failed: {type(e).__name__}: {e}')
            if _mono() - _SQ_STEP_ALERT_AT.get(name, -1e9) >= 600:
                _SQ_STEP_ALERT_AT[name] = _mono()
                try:
                    _send_owner_alert(f'The {name} square-off step failed ({type(e).__name__}); it is retried every '
                                      'pass and the other square-off steps still ran. Check the order-engine log.')
                except Exception:
                    pass
    return n


def tick(db: Session, live_sync: bool = True) -> int:
    """One processing pass: auto-trade, fills/exits, live sync, end-of-day square-off.

    Fenced: every step that can reach the broker or change a row is skipped once `_pass_must_stop()` (the
    lease is lost or past its deadline, or the process is shutting down) - the engine holding the lease does it."""
    if _pass_must_stop():
        return 0
    # Entries are isolated: an exception while looking for NEW trades must never stop the passes below
    # that manage money already in the market (fill sync, stops, square-off).
    created = 0
    try:                                 # today's capital per account, BEFORE any user's entries are looked at
        from radar.utils import load_config as _lc
        from . import capital as _capital
        _capital.refresh_all(db, _lc())
    except Exception as e:
        db.rollback()
        print(f'[order-engine] capital refresh failed: {type(e).__name__}')
    if _pass_must_stop():
        return created
    try:                                 # unfilled ORB limits whose setup was withdrawn: BEFORE new entries, so the
        from radar.utils import load_config as _lc0   # position slot it held is free for them this pass
        created += _withdraw_orb_limits(db, _lc0())
    except Exception as e:
        db.rollback()
        print(f'[order-engine] ORB limit withdrawal check failed: {type(e).__name__}: {e}')
    for _entries in (_auto_trade, _auto_trade_smc):
        if _pass_must_stop():
            break                        # lease lost / shutting down: no NEW trades from this process
        try:
            created += _entries(db)
        except Exception as e:
            db.rollback()
            print(f'[order-engine] {_entries.__name__} failed (exits still run): {type(e).__name__}: {e}')
    from radar.utils import load_config, now_ist
    _cfg = load_config()             # exit-engine knobs (breakeven/partial/velocity)
    _now_i = now_ist()               # IST clock for the velocity-governor cutoff
    if _pass_must_stop():
        return created
    try:                                 # semi tickets: expired / withdrawn (radar calls; never blocks exits)
        created += _expire_awaiting(db)
    except Exception as e:
        db.rollback()
        print(f'[order-engine] ticket expiry check failed: {type(e).__name__}: {e}')
    if _pass_must_stop():
        return created
    try:                                 # unfilled ORB limits end at the new-trade cutoff (never blocks exits)
        created += _expire_orb_limits(db, _cfg)
    except Exception as e:
        db.rollback()
        print(f'[order-engine] ORB limit expiry failed: {type(e).__name__}: {e}')
    if _pass_must_stop():
        return created
    try:                                 # the daily loss limit, for every user who holds something
        created += _loss_guard(db, _cfg)
    except Exception as e:
        db.rollback()
        print(f'[order-engine] loss guard failed: {type(e).__name__}: {e}')
    active = (db.query(Order)
              .filter(Order.status.in_(('pending', 'open')))
              .all())
    # Plus live positions closed in the last hours whose protective orders are not yet confirmed dead at the
    # broker: a failed cancel must be retried even though the row itself is finished.
    active += _closed_rows_to_sweep(db)
    by_user: dict[int, list[Order]] = {}
    for o in active:
        by_user.setdefault(o.user_id, []).append(o)
    if _pass_must_stop():
        return created
    _book_only_passes(db, {uid for uid, rows in by_user.items() if any(o.mode == 'live' for o in rows)})
    if not active or _pass_must_stop():
        if _pass_must_stop():
            return created
        return created + _square_off_all(db)

    changed = 0
    for user_id, orders in by_user.items():
        if _pass_must_stop():
            break                      # shutting down / lease lost: finish cleanly, the next engine carries on
        user = db.get(User, user_id)
        if user is None:
            continue
        paper = [o for o in orders if o.mode != 'live' and o.status != 'closed']
        live = [o for o in orders if o.mode == 'live']
        if paper:
            pm = _price_map(db, user)
            if pm:
                for o in paper:
                    if process_paper(o, pm.get(watchpins.bare(o.symbol)), _cfg, _now_i):
                        changed += 1
        # Sync every pass (~5s) while anything is unsettled: an entry not yet filled, a position without a
        # stop order, or an exit in flight. Otherwise the slower cadence is enough.
        urgent = any((o.status == 'closed' and (_age(o.closed_at) < _UNCONFIRMED_GRACE_SECONDS or o.id in _SWEEP_DIRTY))
                     or (o.status != 'closed' and (o.status == 'pending' or o.exit_order_id
                                                   or (o.stop and not o.stop_order_id and o.id not in _COVERED_BY_USER)))
                     for o in live) or user_id in _BOOK_URGENT
        if live and not (live_sync or urgent):
            try:
                urgent = _cost_stop_due(db, user, live, _cfg)
            except Exception as e:     # a cadence hint, never a reason to skip the rest
                print(f'[order-engine] cost-stop check skipped (user {user_id}): {type(e).__name__}')
        if live and (live_sync or urgent):
            db.commit()                # everything so far is saved before a live pass that may roll back
            try:
                changed += _sync_live(db, user, live)
            except Exception as e:
                db.rollback()          # a half-applied change of the failed pass must not ride on a later commit
                print(f'live order sync skipped (user {user_id}): {type(e).__name__}: {e}')
    if changed:
        db.commit()
    if _pass_must_stop():
        return created + changed         # the engine that holds the lease now does the square-off
    return created + changed + _square_off_all(db)


def _closed_rows_to_sweep(db: Session) -> list:
    """Live positions closed in the last hours: the sweep in _sync_live makes sure none of their orders is left working.
    A position ADOPTED from FYERS can have no entry order id (it was built by a part-filled order) - it is swept too."""
    from datetime import timedelta as _td
    return db.query(Order).filter(
        Order.mode == 'live', Order.status == 'closed', Order.closed_at >= datetime.utcnow() - _td(hours=8),
        (Order.broker_order_id.isnot(None)) | (Order.source == 'fyers')).all()


# Short, so a CRASHED engine is replaced within ~65s (TTL + takeover grace). A heartbeat task renews it every 10s independently of
# the pass, so a slow pass (broker timeouts) never loses the lease while the process is alive.
# Balanced for a SLOW-but-working database (review 2026-12-19): a lease attempt may take up to 20 s (15 s per round
# trip) and the deadline is 45 s after the last good renewal - one slow attempt plus a heartbeat interval fits, so
# the only engine does not fence itself (skipping stops and the 15:00 square-off) just because ADB is slow. Another
# engine can take over only at TTL + grace = 65 s, 20 s after the holder has stopped acting.
_LEASE_TTL_SECONDS = 60
_LEASE_HEARTBEAT_SECONDS = 10
_LEASE_ATTEMPT_SECONDS = 20         # hard cap on one lease attempt (asyncio.wait_for); a hung DB call counts as error
# A lease that has expired is taken over only once it is this much PAST its expiry. Every pod stamps and reads
# the expiry with its own clock; this margin absorbs clock skew between nodes so a holder whose clock runs
# behind is never displaced while it still thinks it holds the lease (split brain).
_LEASE_TAKEOVER_GRACE_SECONDS = 5
# How long shutdown waits for a running pass to finish (inside the pod's 60s termination grace).
_SHUTDOWN_WAIT_SECONDS = 45
# Lease DEADLINE: a pass may act only while the last SUCCESSFUL renewal is younger than TTL - this margin. If the
# heartbeat hangs (a DB round trip that never returns) nothing ever reports "lost"; the deadline still stops this
# process 15 s before the lease it last wrote expires - and another engine needs that expiry + the grace to take it.
_LEASE_SAFETY_SECONDS = 15
_LEASE_RENEWED_AT = [None]          # time.monotonic() of the last successful renewal (set only by the engine loop)
# Per round trip limit (ms) for the lease statements on Oracle (python-oracledb Connection.call_timeout; 0 = none).
_LEASE_CALL_TIMEOUT_MS = 15000
# One loud owner alert when the ACTIVE engine stops acting (lease lost / deadline passed), at most this often.
_STANDBY_ALERT_EVERY_SECONDS = 600
_STANDBY_ALERT_AT = [None]
# Set by the heartbeat when the lease could not be renewed while a pass is running: the pass stops at the next
# user boundary (as on shutdown). Fencing: the holder stops acting within one heartbeat (10s) of losing the lease,
# long before another engine may take it (TTL 45s + grace).
_LEASE_LOST = _threading.Event()


def _lease_past_deadline(now_mono: float | None = None) -> bool:
    import time
    at = _LEASE_RENEWED_AT[0]
    if at is None:
        return False                    # no engine loop in this process (tests, tools): no deadline
    return (now_mono if now_mono is not None else time.monotonic()) - at > _LEASE_TTL_SECONDS - _LEASE_SAFETY_SECONDS


def _pass_must_stop() -> bool:
    """A running pass must stop early: the process is shutting down, it no longer holds the engine lease, or its
    last successful renewal is too old to be sure it still does (deadline)."""
    return (_STOPPING is not None and _STOPPING.is_set()) or _LEASE_LOST.is_set() or _lease_past_deadline()


def _lease_decision(was_leader, status: str, since_renewal: float) -> tuple:
    """(leader, close_sockets, reopen_sockets) after one lease attempt. Pure.
    status: 'held' (renewed/taken), 'lost' (another engine holds it), 'error' (DB unreachable / timed out).
    One transient error while our lease is still valid by the deadline changes nothing (no socket flapping)."""
    if status == 'held':
        return True, False, not was_leader
    if status == 'lost':
        return False, bool(was_leader), False
    if was_leader and since_renewal <= _LEASE_TTL_SECONDS - _LEASE_SAFETY_SECONDS:
        return True, False, False
    return False, bool(was_leader), False


class _call_timeout:
    """Context manager: a per-round-trip limit on ONE driver connection (python-oracledb `Connection.call_timeout`,
    milliseconds), restored on exit. Use it only while the connection is HELD (a Core connection inside its own
    `with`), so it is restored before the connection goes back to the pool - set on a Session's connection it
    leaked: the commit returned the connection to the pool before the restore. A no-op where the driver has no
    such attribute (SQLite). Never raises by itself."""
    def __init__(self, raw, ms: int):
        self.target, self.ms, self.raw, self.old = raw, ms, None, None

    def __enter__(self):
        try:
            raw = self.target
            if hasattr(raw, 'call_timeout'):
                self.raw, self.old = raw, raw.call_timeout
                raw.call_timeout = self.ms
        except Exception:
            self.raw = None
        return self

    def __exit__(self, *exc):
        if self.raw is not None:
            try:
                self.raw.call_timeout = self.old
            except Exception:
                pass
        return False


def _hold_lease(db: Session, holder: str, name: str = 'order-engine', ttl: int = _LEASE_TTL_SECONDS) -> bool:
    """True when the lease is held (see _lease_status)."""
    return _lease_status(db, holder, name, ttl) == 'held'


_LEASE_ENGINE: dict = {}                  # database URL -> an engine without a pool, for the lease only
_LEASE_LAST_ERROR = ['']                  # why the last lease attempt failed (for the log line)


def _lease_bind(bind):
    """On Oracle the lease is taken on a NEW connection every time, never one from the pool. An idle pooled connection
    can be dropped by the network without either side noticing; the next statement on it then waits its full time limit
    before failing (production 2026-12-22: the lease was lost four times that way, while a fresh connection opened in
    0.1 s). One connect every 10 s is cheap. SQLite (tests, dev) keeps its own bind: its database lives in that engine."""
    if bind.dialect.name != 'oracle':
        return bind
    key = str(bind.url)
    if key not in _LEASE_ENGINE:
        import os
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool
        from .db import oracle_connect_args
        _LEASE_ENGINE[key] = create_engine(bind.url, poolclass=NullPool,
                                           connect_args=oracle_connect_args(os.environ.get('DB_DSN', '')))
    return _LEASE_ENGINE[key]


def _lease_status(db: Session, holder: str, name: str = 'order-engine', ttl: int = _LEASE_TTL_SECONDS) -> str:
    """'held' when THIS process is the one order engine allowed to act. A single database row is the lock:
    it is taken (or renewed) only by its current holder, or by anyone once it has expired (by more than
    _LEASE_TAKEOVER_GRACE_SECONDS). Two engines (e.g. the scanner pod and a separate order-engine pod both
    switched on by a deploy) would each place entries, legs and exits; with the lease the second one idles
    until the first stops renewing."""
    from datetime import timedelta
    from sqlalchemy import or_
    from sqlalchemy.exc import IntegrityError
    now = datetime.utcnow()
    stale = now - timedelta(seconds=_LEASE_TAKEOVER_GRACE_SECONDS)
    from sqlalchemy import insert, select, update
    t = EngineLease.__table__
    try:
        # Its OWN connection, held for the whole attempt: the short round-trip limit is set and restored while
        # it is checked out, so it can never reach another thread through the pool (`db` only gives the bind).
        with _lease_bind(db.get_bind()).connect() as conn:
            with _call_timeout(getattr(conn.connection, 'driver_connection', None), _LEASE_CALL_TIMEOUT_MS):
                with conn.begin():
                    n = conn.execute(update(t).where(t.c.name == name, or_(t.c.holder == holder, t.c.expires_at < stale))
                                     .values(holder=holder, expires_at=now + timedelta(seconds=ttl))).rowcount
                    if n == 0 and conn.execute(select(t.c.name).where(t.c.name == name)).first() is None:
                        conn.execute(insert(t).values(name=name, holder=holder, expires_at=now + timedelta(seconds=ttl)))
                        n = 1
        return 'held' if n == 1 else 'lost'
    except IntegrityError:
        return 'lost'       # lost the race to insert the row: the other engine holds it
    except Exception as e:
        _LEASE_LAST_ERROR[0] = f'{type(e).__name__}: {str(e)[:80]}'
        return 'error'


def _safe_rollback(db) -> None:
    try:
        db.rollback()
    except Exception:
        pass


def _release_lease(holder: str, name: str = 'order-engine') -> None:
    """Give the lease up on a clean shutdown (deploy, eviction). Without this a new pod, which has a new
    hostname, would wait out the whole TTL with NO engine running: no fill detection, no stops, no square-off."""
    from .db import SessionLocal
    db = SessionLocal()
    try:
        db.query(EngineLease).filter(EngineLease.name == name, EngineLease.holder == holder).delete(
            synchronize_session=False)
        db.commit()
        print(f'[order-engine] {holder} released the engine lease')
    except Exception as e:
        db.rollback()
        print(f'[order-engine] could not release the lease: {e}')
    finally:
        db.close()


def _renew_lease(holder: str) -> str:
    """Heartbeat: renew (or take) the lease on its own DB session, independent of the engine pass. Returns the
    _lease_status ('held' / 'lost' / 'error')."""
    from .db import SessionLocal
    db = SessionLocal()
    try:
        return _lease_status(db, holder)
    except Exception:
        return 'error'
    finally:
        try:
            db.close()
        except Exception:
            pass


async def run_order_engine() -> None:
    """Background loop: one engine pass every ~5s during market hours (or while a practice sim is on). Only
    the process holding the engine lease acts. A heartbeat keeps the lease alive during long passes; on
    shutdown the running pass is allowed to finish and only then is the lease given up."""
    import asyncio
    import os
    import socket
    import threading
    from radar.utils import is_market_day, now_ist
    from .db import SessionLocal
    global _STOPPING
    _STOPPING = threading.Event()
    holder = f'{socket.gethostname()}:{os.getpid()}'
    print(f'[order-engine] on ({holder}) — paper auto fill/close + live broker sync (market hours)')
    passes = 0
    state = {'leader': None, 'active': False, 'sockets_due': False}
    ticks_day = None
    running = None                      # the pass currently executing in a worker thread, if any

    import time as _time

    def on_status(status: str) -> None:
        """Apply one lease attempt (from the pass loop or the heartbeat) - see _lease_decision."""
        if status == 'held':
            _LEASE_RENEWED_AT[0] = _time.monotonic()
        since = _time.monotonic() - (_LEASE_RENEWED_AT[0] if _LEASE_RENEWED_AT[0] is not None else -1e9)
        was = state['leader']
        leader, close, reopen = _lease_decision(was, status, since)
        if status == 'error':
            print(f'[order-engine] lease renewal failed ({holder}; {_LEASE_LAST_ERROR[0] or "no answer in time"}); '
                  + ('still within the lease deadline' if leader else 'treating the lease as lost'))
        state['leader'] = leader
        if leader:
            _LEASE_LOST.clear()
        else:
            _LEASE_LOST.set()          # a running pass stops at its next step / user (see _pass_must_stop)
        if close:
            _stop_order_sockets()      # they can cancel an OCO sibling; the new holder opens its own
        if reopen:
            state['sockets_due'] = True   # regained: reopen the order sockets on the very next pass, not in ~60 s
        if leader != was:
            print(f'[order-engine] {holder} is now ' + ('ACTIVE (holds the engine lease)' if leader
                  else 'STANDBY (does not hold the engine lease)'))
        if was and not leader:          # the ACTIVE engine stopped acting: tell the owner, once
            _alert_standby('another order engine holds the lease' if status == 'lost'
                           else 'the database did not confirm the lease within its deadline')

    async def attempt(fn, *args) -> str:
        """One lease round trip with a hard limit: a hung DB call counts as an error (its thread may linger)."""
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=_LEASE_ATTEMPT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            return 'error'

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(_LEASE_HEARTBEAT_SECONDS)
            if state['active']:
                on_status(await attempt(_renew_lease, holder))
                if state['leader'] and _lease_past_deadline():
                    on_status('error')

    hb = asyncio.create_task(heartbeat())
    try:
        while True:
            try:
                now = now_ist()
                hhmm = now.strftime('%H:%M')
                market = is_market_day(now.date()) and '09:00' <= hhmm <= '15:45'
                db = SessionLocal()
                try:
                    # Run during market hours OR whenever a user has an accelerated sim session on.
                    state['active'] = bool(market or scanners.any_sim_active(db))
                    if state['active']:
                        on_status(await attempt(_renew_lease, holder))
                        if state['leader'] and not _pass_must_stop():
                            if market and ticks_day != now.date():    # once a day: per-symbol tick sizes
                                ticks_day = now.date()
                                from . import broker_orders
                                n_ticks = await asyncio.to_thread(broker_orders.refresh_tick_sizes)
                                print(f'[order-engine] tick sizes loaded for {n_ticks} symbols')
                            passes += 1
                            # Live broker sync is forced every 4th pass; tick() also syncs on any pass
                            # where something is unsettled.
                            running = asyncio.ensure_future(asyncio.to_thread(tick, db, passes % 4 == 0))
                            await asyncio.shield(running)
                            running = None
                            if market and (passes % 12 == 1 or state.pop('sockets_due', False)):
                                # ~every 60s, and at once after (re)gaining the lease: keep live Order WebSockets up
                                try:
                                    from .order_ws import sync_order_sockets
                                    await asyncio.to_thread(sync_order_sockets, db)
                                except Exception as e:
                                    print(f'[order-engine] order-ws sync error: {e}')
                finally:
                    state['pass_running'] = running is not None and not running.done()
                    if running is not None and not running.done():
                        # Cancelled mid-pass (shutdown): the worker thread cannot be interrupted. Tell it to
                        # stop early and WAIT for it, so the session is not closed under it and the lease is
                        # not handed to the next engine while this one is still placing orders.
                        _STOPPING.set()
                        import time as _t
                        deadline = _t.monotonic() + _SHUTDOWN_WAIT_SECONDS   # inside the pod's 60s grace
                        while not running.done() and _t.monotonic() < deadline:
                            try:                       # shutdown cancels this task more than once; each
                                await asyncio.wait({running}, timeout=1)   # cancel must not end the wait
                            except asyncio.CancelledError:
                                continue
                        state['pass_running'] = not running.done()
                    if state.get('pass_running'):
                        print('[order-engine] the running pass did not finish within the shutdown wait; the lease is '
                              'NOT released (it expires on its own) so no other engine acts while it may still run')
                    else:
                        db.close()
            except Exception as e:
                print(f'[order-engine] tick error: {e}')
            await asyncio.sleep(5)
    finally:
        hb.cancel()
        _LEASE_RENEWED_AT[0] = None
        # Release only when nothing of this process can still act: a pass thread that outlived the shutdown wait
        # keeps the lease until it expires (TTL), so the next engine cannot overlap with it.
        if state['leader'] and not state.get('pass_running'):
            _release_lease(holder)


def _alert_standby(why: str, now_mono: float | None = None) -> None:
    """ONE loud owner alert (and a log line) when the active order engine stops acting - at most one per
    _STANDBY_ALERT_EVERY_SECONDS. If no other engine takes over, nobody is managing stops, targets or the
    square-off. Never raises; never blocks (the send runs on its own thread)."""
    import time
    now_mono = time.monotonic() if now_mono is None else now_mono
    last = _STANDBY_ALERT_AT[0]
    if last is not None and now_mono - last < _STANDBY_ALERT_EVERY_SECONDS:
        return
    _STANDBY_ALERT_AT[0] = now_mono
    text = (f'The order engine stopped acting ({why}). Unless another order engine takes over within about a '
            'minute, nobody is managing stops, targets or the square-off. Check the order-engine pod and the database.')
    print('[order-engine] ALERT: ' + text)
    try:
        _send_owner_alert(text)
    except Exception as e:
        print(f'[order-engine] standby alert not sent: {type(e).__name__}: {e}')


def _send_owner_alert(text: str) -> None:
    """To the owner's support bot (when configured) and to every LIVE user's own alert bot, on a thread."""
    import threading

    def go():
        from .db import SessionLocal
        db = SessionLocal()
        try:
            from .pipeline_alerts import _deliver
            _deliver(db, 'support', '🚨 ' + text)
            for u in db.query(User).filter(User.trading_mode == 'live').all():
                if not u.sim_enabled:
                    _deliver(db, f'u{u.id}', '🚨 ' + text)
        except Exception as e:
            print(f'[order-engine] standby alert delivery failed: {type(e).__name__}: {e}')
        finally:
            db.close()
    threading.Thread(target=go, name='engine-standby-alert', daemon=True).start()


def _stop_order_sockets() -> None:
    """Close every order WebSocket this process holds (best-effort; never raises)."""
    try:
        from .order_ws import _MANAGER
        for uid in _MANAGER.active_users():
            _MANAGER.stop(uid)
    except Exception as e:
        print(f'[order-engine] could not close order sockets: {e}')


# ---------------------------------------------------------------------------------------------------
# LIVE exit side. One rule: a live position is marked closed ONLY from the broker's own fills. Nothing
# here assumes an exit order filled.
# ---------------------------------------------------------------------------------------------------
_POSITION_LAG_SECONDS = 30        # ignore a "flat" positions read this soon after the entry fill
_PARTIAL_ENTRY_WAIT_SECONDS = 0   # a part-filled entry: cancel the rest at once, so the filled part gets its stop
_MAX_STOP_LEG_REJECTS = 3         # stop order refused this many times -> exit the position at market
_STOP_LEG_REJECTS: dict[int, int] = {}      # stop accepted, then REJECTED by the broker: count in the current window
# A stop accepted and then rejected (review 2026-12-18): the count resets only once a stop has been seen WORKING for
# _STOP_WORKING_RESET_SECONDS without a break; every _STOP_REJECT_ALERT_EVERY rejections the user is told again; after
# _STOP_REJECTS_TO_EXIT within _STOP_REJECT_WINDOW_SECONDS an APP position is exited at market (a FYERS-placed or merged
# one never is - it is re-placed and the user told loudly).
_STOP_REJECTS_TO_EXIT = 5
_STOP_REJECT_WINDOW_SECONDS = 30 * 60
_STOP_WORKING_RESET_SECONDS = 5 * 60
_STOP_REJECT_ALERT_EVERY = 3
_STOP_REJECT_AT: dict = {}                  # order id -> [_mono() of each rejection in the window]
_STOP_WORKING_SINCE: dict = {}              # order id -> (stop order id, _mono() first seen working)
_STOP_PLACE_REFUSALS: dict[int, int] = {}   # stop refused outright at placement (reset when one is accepted)
_LEG_UNCERTAIN_GRACE = 30                 # seconds to wait for that leg to show in the book before re-placing
_OWN_CANCELS: set = set()                 # leg order ids WE cancelled (so they are not counted as broker refusals)
_SWEEP_DIRTY: set = set()                 # closed rows that still had something working at the last look
_STOPPING = None                          # threading.Event set at shutdown so a running pass stops early
_ENTRY_COOLDOWN: dict[tuple, float] = {}  # (user id, symbol) -> time of a live entry rejection
_ENTRY_COOLDOWN_SECONDS = 300
_ALERTED: set = set()
_EXIT_NOTES = {'reversal': 'Auto exit: opposite (reversal) signal on the stock.',
               'square_off': 'Squared off at the cutoff.', 'killswitch': 'Kill-switch flatten.',
               'manual': 'Closed manually.', 'stop_fail': 'Exited at market: the stop order could not be placed.'}


def _age(dt) -> float:
    try:
        return (datetime.utcnow() - dt).total_seconds()
    except Exception:
        return 0.0


def _alert(db: Session, user: User, o, kind: str, text: str) -> None:
    """Log + Telegram an urgent live problem, once per (order, kind)."""
    key = (getattr(o, 'id', None), kind)
    if key in _ALERTED:
        return
    _ALERTED.add(key)
    print(f'[order-engine] ALERT user={user.id} order={key[0]} {kind}: {text}')
    try:
        from . import notifications
        notifications.notify_trade_alert(db, user, text)
    except Exception:
        pass


_RISK_ALERTED: dict = {}         # order id -> (rupees at risk when the owner was last told, _mono() then, back within the limit since?)
_RISK_CHECKED: dict = {}         # user id -> _mono() of the last look
_RISK_CHECK_SECONDS = 20
_RISK_OVER = 1.2                 # told from 20% over the limit (rounding, a fill a little off the entry: no noise) ...
_RISK_MORE = 1.25                # ... again when it has grown by another 25%, or came back after being within the limit
_RISK_AGAIN_SECONDS = 900        # (coming back: at most every 15 minutes, for a risk hovering around the line)


def _alert_over_risk(db: Session, user: User) -> int:
    """Tell the owner when an open position can lose clearly more than their risk-per-trade limit, whoever placed or
    enlarged it (2026-12-21: 340 BHARTIARTL, partly added in FYERS, risked 6 times a normal trade; two such trades were
    the whole loss of the week). A message only: nothing is closed, resized or refused. Returns the messages sent."""
    if _mono() - _RISK_CHECKED.get(user.id, -1e9) < _RISK_CHECK_SECONDS:
        return 0
    _RISK_CHECKED[user.id] = _mono()
    rows = db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                  Order.status == 'open').all()
    limits: dict = {}
    sent = 0
    for o in rows:
        left = _remaining(o)
        if left <= 0 or o.exit_order_id or o.stop is None or o.fill_price is None:
            continue
        per = (float(o.fill_price) - float(o.stop)) * (1 if o.side == 'LONG' else -1)
        kind = 'smc' if o.source == 'auto_smc' else ''
        if kind not in limits:
            from .routers.trading import _risk_limit
            limits[kind] = _risk_limit(db, user, o)[0]
        limit = limits[kind]
        if not limit:                                    # no rule set, or it cannot be worked out now
            continue
        risk = per * left
        if risk <= limit * _RISK_OVER:                   # fine, or fine again (also a stop moved into profit)
            if o.id in _RISK_ALERTED:
                _RISK_ALERTED[o.id] = (*_RISK_ALERTED[o.id][:2], True)
            continue
        told, at, back = _RISK_ALERTED.get(o.id, (0, 0, False))
        # Much bigger than last told: always said at once. Otherwise only when it had been within the limit in between.
        if risk < told * _RISK_MORE and not (back and _mono() - at >= _RISK_AGAIN_SECONDS):
            continue
        _RISK_ALERTED[o.id] = (risk, _mono(), False)
        keep = int(limit / per)
        from types import SimpleNamespace
        _alert(db, user, SimpleNamespace(id=f'{o.id}-{_mono():.3f}'), 'over_risk',
               f'{watchpins.bare(o.symbol)}: this trade can lose about ₹{risk:,.0f} if its stop is hit ({left} shares, stop '
               f'{float(o.stop):g}). Your limit for one trade is ₹{limit:,.0f}.'
               + (f' With this stop, {keep} shares would be within it.' if keep >= 1 else ''))
        sent += 1
    return sent


def _live_creds(db: Session, user: User):
    """(app_id, token) for the user's own broker when today's login is valid, else (None, None)."""
    try:
        from .crypto import decrypt
        own = scanners._own_broker(db, user)
        if own is None or not own.token_enc or not scanners._token_is_fresh_today(own):
            return None, None
        return own.app_id, (decrypt(own.token_enc) or None)
    except Exception:
        return None, None


def _remaining(o: Order) -> int:
    return int(o.qty or 0) - int(o.booked_qty or 0)


def _leg_fills(o: Order, book: dict):
    """Shares already exited through the orders attached to this position (stop leg, target leg, market
    exit), their average price, and the per-order filled quantity."""
    fallback = {'stop_order_id': o.stop, 'target_order_id': o.target, 'exit_order_id': o.fill_price or o.entry}
    tot, val, per = 0, 0.0, {}
    for attr in ('stop_order_id', 'target_order_id', 'exit_order_id'):
        bid = getattr(o, attr, None)
        info = book.get(bid) if bid else None
        fq = int((info or {}).get('filled_qty') or 0)
        if info and info.get('status') == 'filled' and not fq:
            fq = int(info.get('qty') or _remaining(o))
        per[attr] = fq
        if fq:
            tot += fq
            val += fq * float(info.get('traded_price') or fallback[attr] or 0)
    return tot, ((val / tot) if tot else None), per


def _drop_leg(o: Order, attr: str, book: dict | None) -> None:
    """Detach a cancelled/rejected exit-side order. Any shares it DID fill are booked first, so the
    position's remaining size and P&L stay right."""
    bid = getattr(o, attr, None)
    info = (book or {}).get(bid) if bid else None
    fq = int((info or {}).get('filled_qty') or 0)
    if fq:
        fallback = {'stop_order_id': o.stop, 'target_order_id': o.target}.get(attr) or o.fill_price or o.entry
        px = float(info.get('traded_price') or fallback)
        basis = o.fill_price if o.fill_price is not None else o.entry
        d = 1 if o.side == 'LONG' else -1
        o.booked_qty = int(o.booked_qty or 0) + fq
        o.booked_pnl = round((o.booked_pnl or 0.0) + (px - basis) * fq * d, 2)
        if not _app_tagged((info or {}).get('tag')):
            _absorb_more(o, fq)                        # a user order adopted as this leg: once it is detached its fills
                                                       # count as "the user's own", and they are already on the row
        _remember_booked(o, bid)                       # its fills are on the row now: never attached (booked) again
    setattr(o, attr, None)


def _booked_ids(o: Order) -> set:
    """Broker order ids whose fills are already booked on this row (orders.booked_order_ids)."""
    return {x for x in str(getattr(o, 'booked_order_ids', None) or '').split(',') if x}


def _remember_booked(o: Order, bid) -> None:
    bid = str(bid or '')
    if bid and bid not in (_EXIT_WANTED, _EXIT_UNCONFIRMED) and ',' not in bid and bid not in _booked_ids(o):
        o.booked_order_ids = ','.join([x for x in str(o.booked_order_ids or '').split(',') if x] + [bid])


def _has_flag(o: Order, ch: str) -> bool:
    return ch in str(getattr(o, 'price_flags', None) or '')


def _set_flag(o: Order, ch: str) -> None:
    if not _has_flag(o, ch):
        o.price_flags = (str(o.price_flags or '') + ch)[:16]


def _entry_proven(o: Order) -> bool:
    """The FYERS-placed shares in this row are priced from the user's own fills (never true for a row written before
    orders.price_flags existed: those were priced from FYERS's day average)."""
    return _has_flag(o, 'F') and not _has_flag(o, 'A')


_INTRADAY_BOOK = ('INTRADAY', 'CO', 'BO')


def _hand_fills_left(db: Session, user_id, sym: str, book_side: int, book: dict, true: dict | None = None):
    """EXCLUSION ATTRIBUTION. The user's own (untagged) intraday fills on one side of a stock today (`book_side` 1 buy /
    -1 sell) that no row of theirs accounts for yet: (shares, cost, lowest price, highest price) - what the order
    book shows in total, less what each of today's rows in the stock has already taken from it at the price it took it:
      * a row whose ENTRY is on that side took its quantity less its own app-tagged entry fill (an adopted position:
        all of it; an app position: only shares merged into it) - at its fill price, which must itself be proven;
      * a row whose EXIT is on that side took the shares it has closed (all, when closed; else the booked part) less
        its own app-tagged exit fills - at the price they were booked at, which must not be an approximate one.
    None when any of that cannot be said exactly (an earlier row priced approximately or written before the fix, a
    fill with no price, a row that sold more than it held). `true` = the trade book's averages {order id: (qty, price)}
    where it has exactly an order's fills; else the order book's traded price."""
    from radar.utils import now_ist
    true = true or {}

    def priced(bid, v):
        f = int(v.get('filled_qty') or 0)
        px = true[bid][1] if (bid in true and int(true[bid][0]) == f) else v.get('traded_price')
        px = float(px or 0)
        return f, (px if px > 0 else None)

    qty, cost, lo, hi = 0, 0.0, None, None
    tagged: dict = {}                                  # app tag -> [(order id, filled, price)]
    for bid, v in (book or {}).items():
        if watchpins.bare(str(v.get('symbol') or '')) != sym or not int(v.get('filled_qty') or 0):
            continue
        if str(v.get('product') or 'INTRADAY').upper() != 'INTRADAY':
            continue                                   # (a CO / BO position is never on a row: audit L-A8)
        side = int(v.get('side') or 0)
        if side not in (1, -1):
            return None
        f, px = priced(bid, v)
        if px is None:
            return None                                # FYERS gave no price for a fill: nothing is proven
        tag = str(v.get('tag') or '')
        if _app_tagged(tag):
            tagged.setdefault(tag, []).append((bid, f, px, side))
            continue
        if side != book_side:
            continue
        qty += f; cost += f * px
        lo = px if lo is None else min(lo, px)
        hi = px if hi is None else max(hi, px)
    today = now_ist().date()
    for r in db.query(Order).filter(Order.user_id == user_id, Order.mode == 'live', Order.sim == 0,
                                    Order.status.in_(('open', 'closed'))).all():
        if watchpins.bare(r.symbol) != sym or _ist_date(r.created_at) != today:
            continue
        d = 1 if r.side == 'LONG' else -1
        rq = int(r.qty or 0)
        if d == book_side:                             # its ENTRY is on this side
            own = [x for x in tagged.get(f'rr{r.id}', []) if x[3] == book_side]
            own_q, own_cost = sum(x[1] for x in own), sum(x[1] * x[2] for x in own)
            take = rq - own_q
            if take < 0:
                return None
            if take:
                if r.fill_price is None or not _entry_proven(r):
                    return None
                qty -= take; cost -= rq * float(r.fill_price) - own_cost
        else:                                          # its EXIT is on this side
            done = rq if r.status == 'closed' else int(r.booked_qty or 0)
            mine = [x for t, xs in tagged.items() for x in xs if x[3] == book_side
                    and (t in (f'rr{r.id}s', f'rr{r.id}t') or t.startswith(f'rr{r.id}x'))]
            if r.status != 'closed':                   # an open row: only what is booked on it (a leg still working
                booked = _booked_ids(r)                # with fills is not)
                mine = [x for x in mine if x[0] in booked]
            own_q, own_cost = sum(x[1] for x in mine), sum(x[1] * x[2] for x in mine)
            take = done - own_q
            if take < 0:
                return None
            if take:
                if r.fill_price is None or _has_flag(r, 'X'):
                    return None
                # the user's own orders adopted as this row's legs are priced from the book; anything else it closed
                # was closed OUTSIDE the app and must have been priced from the user's fills ('P')
                ids = {r.stop_order_id, r.target_order_id, r.exit_order_id} | _booked_ids(r)
                legs = sum(int(v.get('filled_qty') or 0) for bid, v in (book or {}).items()
                           if bid in ids and not _app_tagged(v.get('tag')) and int(v.get('side') or 0) == book_side
                           and watchpins.bare(str(v.get('symbol') or '')) == sym)
                if take > legs and not _has_flag(r, 'P'):
                    return None
                got = (r.gross_pnl if r.gross_pnl is not None else r.pnl) if r.status == 'closed' else r.booked_pnl
                value = done * float(r.fill_price) + d * float(got or 0.0)
                qty -= take; cost -= value - own_cost
    return qty, cost, lo, hi


def _lot_from_fills(left, n: int):
    """The price of `n` shares when the unattributed fills are exactly those shares and the price lies inside the range
    that traded - else None."""
    if left is None or int(n) <= 0:
        return None
    qty, cost, lo, hi = left
    if qty != int(n) or lo is None:
        return None
    px = cost / int(n)
    if not (lo - 0.005 <= px <= hi + 0.005):
        return None                                    # outside what traded: the attribution is wrong somewhere
    return min(max(px, lo), hi)


def _lot_cost(db: Session, user: User, sym: str, side: str, n: int, book: dict, app_id=None, token=None):
    """What the `n` shares the user bought (sold short) in FYERS - the lot being adopted or merged now - really cost:
    the stock's untagged entry-side fills today less what earlier rows already account for (`_hand_fills_left`). FYERS's
    own average for the position is a DAY average: it blends in every earlier trade in the stock today (owner's
    BHARTIARTL / POLICYBZR, 2026-12-18), so it is never used when this proves the price. None = not proven; the caller
    still adopts/merges at once (protection first) and marks the entry approximate.
    The trade book (true, untruncated averages) is read ONCE and only when the order book already proves the lot; when
    it cannot be read the order book's prices are used (accurate to a paisa a share)."""
    try:
        sym = watchpins.bare(sym)
        book_side = 1 if side == 'LONG' else -1
        left = _hand_fills_left(db, user.id, sym, book_side, book)
        # (the order book's prices can be a paisa off: only the QUANTITY must match before the one trade-book read;
        # the price-range check is made on the true prices below)
        if left is None or left[0] != int(n) or left[2] is None:
            return None
        true = {}
        if app_id and token:
            from .broker_orders import fetch_trade_averages, OrderError
            try:
                true = fetch_trade_averages(app_id, token)
            except OrderError:
                true = {}
        return _lot_from_fills(_hand_fills_left(db, user.id, sym, book_side, book, true), n)
    except Exception as e:                             # pricing is never a reason not to adopt
        print(f'[order-engine] lot cost not worked out for {sym}: {type(e).__name__}: {e}')
        return None


def _resolve_entry(o: Order, info: dict) -> bool:
    """Advance a PENDING live entry from its order-book record. A cancelled order that had already
    part-filled becomes an OPEN position of the filled size (it is real and needs a stop)."""
    st, fq = info.get('status'), int(info.get('filled_qty') or 0)
    if st == 'filled' or (st in ('cancelled', 'rejected') and fq > 0):    # what filled is held, however the rest ended
        if st != 'filled' and fq < int(o.qty or 0):
            if o.margin_used and o.qty:
                o.margin_used = round(o.margin_used * fq / o.qty, 2)
            o.note = ((o.note or '') + f' [PART FILL {fq}/{o.qty}]')[:255]
            o.qty = fq
        elif fq > 0 and fq != int(o.qty or 0):
            # FYERS filled a different size than the row says (a size change that reached FYERS but was not saved
            # here, or the reverse). What is HELD is what FYERS filled: the row follows, so the stop is sized to it.
            if o.margin_used and o.qty:
                o.margin_used = round(o.margin_used * fq / o.qty, 2)
            o.note = ((o.note or '') + f' [FILLED {fq}, ROW SAID {o.qty}]')[:255]
            o.qty = fq
        o.status = 'open'
        o.fill_price = info.get('traded_price') or o.entry
        o.filled_at = datetime.utcnow()
        if o.init_stop is None:
            o.init_stop = o.stop   # the ORIGINAL stop, for 1R math (the ORB cost stop measures R from it)
        o.exit_sent_at = None      # while pending this held the entry send time
        decision_log.on_fill(o)    # pure recording; never raises
        return True
    if st in ('cancelled', 'rejected'):
        o.status = st
        o.closed_at = datetime.utcnow()
        return True
    return False


# exit_order_id values while an exit is under way:
#   'W'   WANTED  - the exit is decided but nothing is sent yet; the protective legs are being cancelled.
#                   While a row is WANTED the engine never re-places its legs, and every pass drives it on.
#   '?'   SENT, UNCONFIRMED - the market exit was sent and the reply was lost; it is looked up by its tag.
#   <id>  the broker id of the exit order.
_EXIT_WANTED = 'W'
_EXIT_UNCONFIRMED = '?'
_EXIT_STUCK_ALERT_SECONDS = 60
_EXIT_REFUSED: dict[int, float] = {}   # order id -> when the broker refused its exit (or it was unsendable)
_EXIT_RETRY_SECONDS = 60               # wait this long before trying that exit again


def _own_unbooked_fills(o: Order, book: dict):
    """The row's OWN exit-side fills not booked on it yet: its attached stop/target/exit orders and every order carrying
    its tags (rr<id>s / rr<id>t / rr<id>x...), less those already booked (orders.booked_order_ids). Returns
    (qty, cost, untagged qty, untagged cost) - the untagged part = the user's own orders adopted as its legs, which
    `_hand_fills_left` also counts as the user's - or None when a fill has no price."""
    exit_side = -1 if o.side == 'LONG' else 1
    done = _booked_ids(o)
    ids = {x for x in (o.stop_order_id, o.target_order_id, o.exit_order_id)
           if x and x not in (_EXIT_WANTED, _EXIT_UNCONFIRMED)}
    sym = watchpins.bare(o.symbol)
    q = uq = 0
    c = uc = 0.0
    for bid, v in (book or {}).items():
        f = int(v.get('filled_qty') or 0)
        if not f or bid in done or int(v.get('side') or 0) != exit_side \
                or watchpins.bare(str(v.get('symbol') or '')) != sym:
            continue
        tag = str(v.get('tag') or '')
        if not (bid in ids or tag in (f'rr{o.id}s', f'rr{o.id}t') or tag.startswith(f'rr{o.id}x')):
            continue
        px = float(v.get('traded_price') or 0)
        if px <= 0:
            return None
        q += f; c += f * px
        if not _app_tagged(tag):
            uq += f; uc += f * px
    return q, c, uq, uc


def _exit_px_from_fills(db: Session, o: Order, bk: dict, want: int):
    """Exact exit price for `want` shares from fills: the row's own unbooked fills, topped up by the user's own hand
    fills that no row accounts for (`_hand_fills_left`) - when together they are exactly `want` shares. Else None."""
    own = _own_unbooked_fills(o, bk)
    if own is None:
        return None
    oq, oc, uq, uc = own
    if oq == want:
        return oc / want
    if oq > want:
        return None
    left = _hand_fills_left(db, o.user_id, watchpins.bare(o.symbol), -1 if o.side == 'LONG' else 1, bk)
    if left is None:
        return None
    lq, lc, lo, hi = left
    hand = _lot_from_fills((lq - uq, lc - uc, lo, hi), want - oq)   # (the user's orders adopted as legs are in `own`)
    if hand is None:
        return None
    return (oc + hand * (want - oq)) / want


def _only_own_legs_explain(db: Session, o: Order, bk: dict) -> bool:
    """A flat position whose shares no fill in the book explains: one of the row's own legs is still WORKING in it, and
    there is no exit-side fill of the user's (or the broker's square-off) that no row accounts for. Then it is almost
    certainly our own leg that filled and the book lags; any other explanation (a hand sale) is not waited for - the
    legs are cancelled at once."""
    try:
        if not any((bk.get(x) or {}).get('status') == 'pending'
                   for x in (o.stop_order_id, o.target_order_id, o.exit_order_id)
                   if x and x not in (_EXIT_WANTED, _EXIT_UNCONFIRMED)):
            return False
        own = _own_unbooked_fills(o, bk)
        left = _hand_fills_left(db, o.user_id, watchpins.bare(o.symbol), -1 if o.side == 'LONG' else 1, bk)
        return own is not None and left is not None and left[0] - own[2] == 0
    except Exception:
        return False


_FLAT_WAITS: dict = {}          # order id -> _mono() when FYERS first showed it flat with no fill in the book to price it
_FLAT_WAIT_SECONDS = 15         # ...its legs are cancelled at once; only the CLOSE waits this long for the fills


def _flat_exit_price(db: Session, o: Order, net: dict | None, book: dict | None = None, n: int | None = None,
                     fresh=None, may_wait: bool = False):
    """Exit price for `n` shares (default: all that is left) of a position FYERS shows closed (by our own legs whose
    fills the order book does not show yet, by the user in the FYERS app, or by the broker's own square-off).
    Returns (price, quality):
      'exact'   from fills (`_exit_px_from_fills`): the row's own unbooked leg/exit fills, plus the user's own untagged
                exit-side fills that no row accounts for yet, are EXACTLY those shares. `fresh` (a callable returning
                a newer order book) is tried once when the pass's book does not show them yet;
      'wait'    (only with may_wait) not proven, and one of the row's own legs is still WORKING in the book - most
                likely it filled and the book lags the positions reply (review test_15): the caller cancels the legs
                at once and waits up to _FLAT_WAIT_SECONDS for the fills (`_flat_wait_pass`);
      'approx'  the last traded price - said so on the row. Never FYERS's day sell/buy average: it blends in every
                other trade in the stock today (audit L-A7: a +10 close booked as -20);
      'unknown' the broker told us nothing (e.g. a row carried over from an earlier day): the fill price is
                used so the row can close, and the P&L is explicitly not real.
    The row remembers which it was (price_flags P / X), so a later lot in the stock is never proven from an
    approximate price."""
    net = net or {}
    want = _remaining(o) if n is None else int(n)
    px = None
    last_book = book
    try:
        if book is not None and want > 0:
            px = _exit_px_from_fills(db, o, book, want)
            if px is None and fresh is not None:
                newer = fresh()
                if newer is not None:
                    last_book = newer
                    px = _exit_px_from_fills(db, o, newer, want)
    except Exception as e:                             # pricing is never a reason not to close the row
        print(f'[order-engine] exit fills not read for order {o.id}: {type(e).__name__}: {e}')
        px = None
    if px:
        _FLAT_WAITS.pop(o.id, None)
        _set_flag(o, 'P')
        return px, 'exact'
    if may_wait and last_book is not None and _only_own_legs_explain(db, o, last_book):
        return None, 'wait'
    _FLAT_WAITS.pop(o.id, None)
    _set_flag(o, 'X')
    if net.get('last_price'):
        return float(net['last_price']), 'approx'
    return (o.fill_price or o.entry), 'unknown'


def _flat_note(quality: str) -> str:
    return {'exact': '', 'approx': ' [exit price approximate: last traded price]'}.get(quality, _PRICE_UNKNOWN_NOTE)


_PRICE_UNKNOWN_NOTE = ' [EXIT PRICE UNKNOWN: closed outside the app; P&L here is not real - see the FYERS contract note]'


def _exit_tag(o: Order, n: int | None = None) -> str:
    """Tag of exit attempt n for this position (default: the attempt currently in flight). Every attempt has
    its OWN tag, so an earlier attempt's order (rejected, or already booked) can never be mistaken for the
    current one."""
    return f'rr{o.id}x{int(o.exit_attempt or 0) if n is None else n}'


def _exit_resolved(o: Order) -> None:
    """The exit attempt in flight is finished (rejected, booked, or known not to exist): step the counter so
    its tag is retired and the next send uses a fresh one."""
    o.exit_attempt = int(o.exit_attempt or 0) + 1


def _exit_live(db: Session, user: User, app_id, token, o: Order, reason: str, book: dict | None = None,
               positions: dict | None = None) -> bool:
    """The ONE way a live position is exited by us (reversal, square-off, kill switch, manual Close, stop
    failure). It only CLAIMS the exit (atomically, so the engine and a web request cannot both own it) and
    then hands over to `_drive_exit`, which the engine also calls every pass until the exit is done.
    Returns True when an exit is under way or the position turned out to be closed already; False when the
    exit was abandoned (the position stays open and its legs are put back by the next sync)."""
    if o.status != 'open' or o.mode != 'live':
        return False
    if not (app_id and token):
        _note_once(o, 'EXIT NOT SENT: no broker login')
        _alert(db, user, o, 'exit_no_login', f'{watchpins.bare(o.symbol)}: could not exit ({reason}) because '
               f'today\'s broker login is missing. The position is still open at the broker.')
        return False
    import time as _time
    if _time.time() - _EXIT_REFUSED.get(o.id, 0) < _EXIT_RETRY_SECONDS:
        return False   # just refused: keep the stop on and retry later, instead of cancel/re-place every pass
    if reason in _CLOSE_ALL_REASONS and o.id not in _ABSORB_MISMATCH \
            and _mono() - _REDRIVE_AT.get(o.id, -1e9) < _REDRIVE_SECONDS:
        return False   # its last exit ended "closed by your own FYERS orders": re-checked every 10 s, not every pass
                       # (every pass while the safety net has a sighting in progress)
    if reason in _CLOSE_ALL_REASONS and _row_book(o) and book is not None and positions is not None:
        # A close-all looks at the pass's shared reads first: when the count would cap the exit below what FYERS AND the
        # book hold (the safety net's case), nothing is claimed - the row's own stop keeps working (it protects the
        # shares) instead of being cancelled and re-placed every pass - until the net confirms. Otherwise (or then) the
        # full exit runs, sized from FRESH reads.
        if _net_precheck(db, user, app_id, token, o, book, positions) == 'wait':
            return False
    claimed = (db.query(Order).filter(Order.id == o.id, Order.status == 'open', Order.exit_order_id.is_(None))
               .update({'exit_order_id': _EXIT_WANTED, 'exit_reason': reason,
                        'exit_sent_at': datetime.utcnow()}, synchronize_session=False))
    db.commit()
    db.refresh(o)
    if not claimed:
        return o.status == 'open' and bool(o.exit_order_id)   # someone else already owns the exit
    return _drive_exit(db, user, app_id, token, o, book, positions)


def _stock_rows(db: Session, o: Order) -> list:
    """The user's open live rows in this row's stock (this one included), newest first."""
    sym = watchpins.bare(o.symbol)
    rows = [x for x in db.query(Order).filter(Order.user_id == o.user_id, Order.mode == 'live',
                                                Order.status == 'open').all() if watchpins.bare(x.symbol) == sym]
    if o not in rows:
        rows.append(o)
    return sorted(rows, key=lambda x: (x.created_at or datetime.min, x.id or 0), reverse=True)


def _stock_alloc(db: Session, o: Order, held: int, book: dict | None = None):
    """FYERS holds `held` shares of the stock in this row's direction; the user's rows in it hold sum(remaining). The
    shortfall (shares sold outside the platform) is allocated to the NEWEST rows first: how much of it falls on THIS
    row. With one row it is simply max(0, remaining - held). None when the user has rows on BOTH sides of the stock
    (never expected; nothing is decided then)."""
    rows = _stock_rows(db, o) if db is not None else [o]
    if any(x.side != o.side for x in rows):
        return None
    # Each row's shares still held: its remaining less what its OWN legs have already sold and is not booked yet (a
    # part-filled stop/target) - those sales are the row's, never "sold outside the platform" for another row.
    own = {id(x): max(0, _remaining(x) - (_leg_fills(x, book)[0] if book else 0)) for x in rows}
    shortfall = max(0, sum(own.values()) - max(0, int(held)))
    for x in rows:
        take = min(own[id(x)], shortfall)
        if x is o or x.id == o.id:
            return take
        shortfall -= take
    return 0


def _unabsorbed_share(db: Session, o: Order, book: dict) -> int:
    """The user's exit fills not yet reflected in the rows (U - absorbed) that fall on THIS row. With one row in the stock
    that is simply U - absorbed (unchanged). With several, the stock's unabsorbed sales (U - the highest count among
    its rows) are allocated ONCE, newest row first - never subtracted from every row."""
    legs = _open_legs(db, o.user_id)
    u = _user_exit_fills(book, o, legs)
    rows = _stock_rows(db, o)
    if len(rows) <= 1:
        return u - _absorbed(db, o, book)
    new = u - max(_absorbed(db, x, book) for x in rows)
    for x in rows:
        take = min(_remaining(x), max(0, new))
        if x is o or x.id == o.id:
            return take
        new -= take
    return 0


def _last_row_left(db: Session, o: Order, book: dict, positions):
    """CLOSE-ALL with several rows in the stock: when this is the LAST of them still to be exited (the others closed in
    this close-all, or their exits are on the way), what FYERS still holds in the stock in this direction - the smaller
    of the positions read and the order book, less the others' exits not filled yet - so nothing is left over (shares
    the user added on top included). None when it does not apply (one row in the stock, or another row still to go)."""
    from datetime import timedelta as _td
    sym = watchpins.bare(o.symbol)
    # Another row in the stock whose ENTRY is still pending may already be (part-)filled at the broker without the row
    # knowing yet: its shares are not this row's to sell. Never sweep the stock then - each row exits its own.
    if any(watchpins.bare(x.symbol) == sym for x in db.query(Order).filter(
            Order.user_id == o.user_id, Order.mode == 'live', Order.status == 'pending', Order.id != o.id).all()):
        return None
    today = [x for x in db.query(Order).filter(Order.user_id == o.user_id, Order.mode == 'live', Order.id != o.id).all()
             if watchpins.bare(x.symbol) == sym and x.side == o.side
             and (x.status == 'open' or (x.status == 'closed' and x.exit_reason in _CLOSE_ALL_REASONS and x.closed_at
                                         and x.closed_at >= datetime.utcnow() - _td(minutes=10)))]
    # Every other OPEN row must have its exit REALLY at the broker (an id in the book) - one that is only WANTED or
    # UNCONFIRMED still holds its own shares and must never be sold by this row.
    if not today or any(x.status == 'open' and (not x.exit_order_id or x.exit_order_id in (_EXIT_WANTED, _EXIT_UNCONFIRMED)
                                                or x.exit_order_id not in book) for x in today):
        return None
    pn = (positions or {}).get(sym) if positions is not None else None
    bh = _book_held(book, o)
    if pn is None or bh is None:
        return None
    nq = int(pn.get('net_qty') or 0)
    held = min(max(0, nq) if o.side == 'LONG' else max(0, -nq), bh)
    pending = sum(max(0, int((book.get(x.exit_order_id) or {}).get('qty') or 0)
                      - int((book.get(x.exit_order_id) or {}).get('filled_qty') or 0))
                  for x in today if x.status == 'open' and (book.get(x.exit_order_id) or {}).get('status') == 'pending')
    return max(0, held - pending)


def _others_in_stock(db: Session, o: Order) -> int:
    """Shares the user's OTHER open live rows in this stock hold in the same direction (FYERS's figures are per stock)."""
    sym = watchpins.bare(o.symbol)
    return sum(_remaining(x) for x in db.query(Order).filter(
        Order.user_id == o.user_id, Order.mode == 'live', Order.status == 'open', Order.side == o.side,
        Order.id != o.id).all() if watchpins.bare(x.symbol) == sym)


class _PassReads:
    """One order-book and one positions read, taken on first use and shared by every row a close-all pass handles."""
    def __init__(self, app_id, token):
        self.app_id, self.token, self.v = app_id, token, None

    def get(self):
        if self.v is None:
            from .broker_orders import fetch_orderbook, fetch_positions, OrderError
            try:
                bk = fetch_orderbook(self.app_id, self.token)
            except OrderError:
                bk = None
            try:
                ps = fetch_positions(self.app_id, self.token)
            except OrderError:
                ps = None
            self.v = (bk, ps)
        return self.v


def _net_precheck(db: Session, user: User, app_id, token, o: Order, book, positions) -> str:
    """The safety net's confirmation reading for a row whose exit ended "closed by your own FYERS orders" with FYERS
    still holding more: 'wait' (nothing to do this pass - sighting recorded) or 'drive' (do the full exit: the net is
    confirmed, the mismatch is gone, or something else changed - a leg filled, the user has exit orders working)."""
    from .broker_orders import fetch_orderbook, fetch_positions, OrderError
    try:
        book = book if book is not None else fetch_orderbook(app_id, token)
        positions = positions if positions is not None else fetch_positions(app_id, token)
    except OrderError:
        return 'drive'
    sym = watchpins.bare(o.symbol)
    if any(int((book.get(b) or {}).get('filled_qty') or 0) for b in (o.stop_order_id, o.target_order_id) if b):
        return 'drive'
    stops, targets = _user_protective_orders(book, sym, o.side, {o.stop_order_id, o.target_order_id})
    if stops or targets:
        return 'drive'                                 # the user has exit orders working: the drive cancels them first
    pn = (positions or {}).get(sym)
    bh = _book_held(book, o)
    if pn is None or bh is None:
        return 'drive'
    new = _unabsorbed_share(db, o, book)
    if new <= 0:
        _ABSORB_MISMATCH.pop(o.id, None)
        return 'drive'                                 # no cap: a plain exit
    capped = _remaining(o) - new
    if capped > 0:
        return 'drive'                                 # part of it is sent now (the net looks again for the rest)
    nq = int(pn.get('net_qty') or 0)
    held = min(max(0, nq) if o.side == 'LONG' else max(0, -nq), bh) - _others_in_stock(db, o)
    if held <= 0:
        _ABSORB_MISMATCH.pop(o.id, None)
        return 'drive'
    now_ = _mono()
    first, last = _ABSORB_MISMATCH.get(o.id, (now_, now_))
    if now_ - last > _ABSORB_GAP_SECONDS:
        first = now_
    _ABSORB_MISMATCH[o.id] = (first, now_)
    return 'drive' if now_ - first >= _ABSORB_CONFIRM_SECONDS else 'wait'


_CLOSE_ALL_SEEN: dict = {}      # (user id, bare symbol) -> {'ids': user orders working when the close-all began, 'at': IST}


def _record_close_all(o: Order, book: dict) -> None:
    """When a close-all (square-off / loss limit) first drives an exit in a stock: the user's untagged intraday orders
    working in it THEN. Only those (and ones FYERS says were placed before then) may be cancelled by the backstop."""
    from radar.utils import now_ist
    key = (o.user_id, watchpins.bare(o.symbol))
    rec = _CLOSE_ALL_SEEN.get(key)
    if rec is not None and (now_ist() - rec['at']).total_seconds() < 600:
        return                                         # this close-all already recorded what was working
    ids = set()
    for bid, v in (book or {}).items():
        if watchpins.bare(str(v.get('symbol') or '')) == key[1] and v.get('status') == 'pending' \
                and not _app_tagged(v.get('tag')) and str(v.get('product') or 'INTRADAY').upper() in ('INTRADAY', 'CO', 'BO'):
            ids.add(bid)
    _CLOSE_ALL_SEEN[key] = {'ids': ids, 'at': now_ist()}


def _placed_before(v: dict, when) -> bool:
    """FYERS's orderDateTime ('DD-MMM-YYYY hh:mm:ss', IST) is in an EARLIER second than `when` (an aware IST time).
    Unknown or unparseable -> False (never assumed old)."""
    raw = v.get('placed_at')
    if not raw or when is None:
        return False
    try:
        from radar.utils import IST
        t = datetime.strptime(str(raw).strip(), '%d-%b-%Y %H:%M:%S').replace(tzinfo=IST)
    except (ValueError, TypeError):
        return False
    return t < when.replace(microsecond=0)


def _drive_exit(db: Session, user: User, app_id, token, o: Order, book: dict | None = None,
                positions: dict | None = None) -> bool:
    """Move a WANTED exit one step forward. Safe to call again and again, from any process:
      1. cancel every protective leg of this position that is still working (found by order id AND by tag,
         so a leg whose placement reply was lost is included). If any still shows as working, stop here and
         try again next pass - the legs are not re-placed meanwhile, so this converges;
      2. book what the legs already exited; if that covers the position, it is closed;
      3. check the broker's net position (flat -> close, nothing sent; smaller -> cap; opposite -> abandon);
      4. take the SEND claim (WANTED -> SENT, atomic) and send exactly one market exit tagged rr<id>x.
    The row stays OPEN until _sync_live sees the exit fill and books the real price."""
    from .broker_orders import (square_off_live, cancel_live_order, fetch_orderbook, fetch_positions,
                                OrderError, BrokerUncertain)
    import time as _time
    reason = o.exit_reason or 'manual'
    leg_tags = {f'rr{o.id}s': 'stop_order_id', f'rr{o.id}t': 'target_order_id'}

    # One book (owner, 2026-12-16): closing a WHOLE position first cancels the user's own exit orders for that stock
    # in FYERS (they would sell into a reverse position once the exit has made the account flat), waits until FYERS
    # shows them done (a triggered one may fill meanwhile - the exit then sends only what is still held), and only
    # then exits. Only when this is the platform's last open row in the stock.
    sym_b = watchpins.bare(o.symbol)
    # Square-off and the daily loss limit close EVERY row of the user, so the stock is being closed as a whole even
    # when two rows hold it; a manual Close of one of them is not (the other still holds shares).
    close_all = reason in _CLOSE_ALL_REASONS
    user_side = bool(_row_book(o) and o.mode == 'live' and (close_all or not any(
        watchpins.bare(x.symbol) == sym_b for x in db.query(Order).filter(
            Order.user_id == o.user_id, Order.mode == 'live', Order.status == 'open', Order.id != o.id).all())))

    def user_exits(bk: dict) -> set:
        if not user_side:
            return set()
        stops, targets = _user_protective_orders(bk, sym_b, o.side, {o.stop_order_id, o.target_order_id})
        ids = {bid for bid, _ in stops + targets}
        if reason == 'square_off':
            # At SQUARE-OFF the day is over for this stock: the user's own pending ENTRY orders in it go too (a fill after
            # the cutoff would leave a position for FYERS's own 15:20 square-off). Not for a mid-day loss limit.
            es, et = _user_protective_orders(bk, sym_b, 'SHORT' if o.side == 'LONG' else 'LONG', set())
            ids |= {bid for bid, _ in es + et}
        return ids

    def working(bk: dict) -> set:
        ids = {bid for bid in (o.stop_order_id, o.target_order_id)
               if bid and (bk.get(bid) or {}).get('status') == 'pending'}
        ids |= {bid for bid, v in bk.items() if v.get('tag') in leg_tags and v.get('status') == 'pending'}
        ids |= user_exits(bk)
        return ids

    def release(marker: str, detail: str = '', own_orders: bool = False) -> bool:
        if book:   # legs we cancelled are detached now, so the next sync re-places them without counting a refusal
            for attr in ('stop_order_id', 'target_order_id'):
                if (book.get(getattr(o, attr)) or {}).get('status') in ('cancelled', 'rejected'):
                    _drop_leg(o, attr, book)
        o.exit_order_id = None; o.exit_sent_at = None; o.exit_reason = None
        if own_orders:
            _REDRIVE_AT[o.id] = _mono()                # re-claimed at a steady pace; the net keeps its sightings
        else:
            _ABSORB_MISMATCH.pop(o.id, None)           # this exit is over for another reason: no sightings carry on
            _REDRIVE_AT.pop(o.id, None)
        _note_once(o, marker, detail)
        db.commit()
        return False

    if o.exit_order_id != _EXIT_WANTED:
        return bool(o.exit_order_id)
    _cancelled_now = False
    if _age(o.exit_sent_at) > _EXIT_STUCK_ALERT_SECONDS:
        _alert(db, user, o, 'exit_stuck', f'{watchpins.bare(o.symbol)}: the exit ({reason}) has not gone out '
               f'yet because its stop/target orders could not be cancelled. Still retrying.')
    _fresh_book = book is None
    try:
        if book is None:
            book = fetch_orderbook(app_id, token)
        if user_side:
            _absorbed(db, o, book, _open_legs(db, o.user_id))   # counted BEFORE anything of theirs is cancelled
            if close_all:
                _record_close_all(o, book)
        live = working(book)
        theirs = user_exits(book)
        if theirs:
            desc = ', '.join(f"{book[b].get('qty')}@{book[b].get('stop_price') or book[b].get('limit_price')}"
                             for b in sorted(theirs))
            _alert(db, user, o, 'book_user_orders_cancelled', f'{sym_b}: closing this position ({reason}). Your own '
                   f'FYERS order(s) for this stock ({desc}) are being cancelled first, so nothing can sell into a '
                   f'reverse position after the exit.')
        if live:
            _cancelled_now = True
            for bid in live:
                try:
                    cancel_live_order(app_id, token, bid)
                    _OWN_CANCELS.add(bid)
                except OrderError:
                    pass
            book = fetch_orderbook(app_id, token)
            if working(book):
                return True            # a cancel has not taken effect yet: stay WANTED, continue next pass
    except OrderError:
        return True                    # broker unreachable: stay WANTED, continue next pass
    if user_side and not _cancelled_now and not _fresh_book:
        # A one-book exit is sized from a FRESH order book (the user's own fills since a shared square-off snapshot are
        # in it - it is the cap and the veto), never from a snapshot taken for other rows. Anything the user placed
        # after that snapshot is cancelled now, before the exit, exactly like the rest.
        try:
            book = fetch_orderbook(app_id, token)
            late = working(book)
            if late:
                _cancelled_now = True
                for bid in late:
                    try:
                        cancel_live_order(app_id, token, bid)
                        _OWN_CANCELS.add(bid)
                    except OrderError:
                        pass
                book = fetch_orderbook(app_id, token)
                if working(book):
                    return True        # a cancel has not taken effect yet: stay WANTED, continue next pass
        except OrderError:
            return True                # unreadable: stay WANTED, continue next pass
    for kind, attr, tag in (('stop', 'stop_order_id', f'rr{o.id}s'), ('target', 'target_order_id', f'rr{o.id}t')):
        if _leg_reply_pending(o, kind) and not getattr(o, attr) and \
                not any(v.get('tag') == tag for v in book.values()):
            return True                # that leg was sent moments ago and is not listed yet: wait for it
    _done = _booked_ids(o)               # (never one whose fills are already booked on the row: audit L-A1)
    for tag, attr in leg_tags.items():   # a leg known only by its tag joins the row so its fills are counted
        if not getattr(o, attr):
            found = next((bid for bid, v in book.items() if v.get('tag') == tag and int(v.get('filled_qty') or 0)
                          and bid not in _done), None)
            if found:
                setattr(o, attr, found)
    prior = next((bid for bid, v in book.items() if v.get('tag') == _exit_tag(o)
                  and v.get('status') in ('pending', 'filled')), None)
    if prior:                          # an exit of ours is already at the broker: never send another
        o.exit_order_id = prior
        db.commit()
        return True
    fq, avg, per = _leg_fills(o, book)
    if fq >= _remaining(o) > 0:        # a leg got there first: the position is already out
        o.exit_order_id = None; o.exit_sent_at = None
        mark_closed(o, avg, note='Stopped out (protective stop leg).' if per['stop_order_id'] else
                    'Target hit (protective target leg).', reason='stop' if per['stop_order_id'] else 'target')
        db.commit()
        return True
    _drop_leg(o, 'stop_order_id', book)
    _drop_leg(o, 'target_order_id', book)
    qty = _remaining(o)
    if positions is None or _cancelled_now or user_side:
        # A positions read shared by this square-off pass is used only for a row outside the one book with nothing
        # cancelled in this drive; a one-book drive (and the net) always reads FYERS now, after the user's orders are gone.
        try:
            positions = fetch_positions(app_id, token)
        except OrderError:
            positions = None           # can't verify: exiting is still the safer side
    if positions is not None and _age(o.filled_at) > _POSITION_LAG_SECONDS:
        net = positions.get(watchpins.bare(o.symbol))
        entry_today = _traded_today(o, book)
        # The symbol missing from the list means "flat" ONLY for a position not opened today (FYERS lists every
        # symbol traded today, even at zero). Missing although we bought it today = an incomplete reply: treat
        # as unknown and exit what we hold rather than assume we are flat.
        if net is not None or not entry_today:
            nq = int((net or {}).get('net_qty') or 0)
            if nq == 0:
                o.exit_order_id = None; o.exit_sent_at = None
                px, quality = _flat_exit_price(db, o, net, book)
                mark_closed(o, px, note='Closed at broker (position already flat).' + _flat_note(quality),
                            reason=reason)
                if quality == 'unknown':
                    _alert(db, user, o, 'price_unknown', f'{watchpins.bare(o.symbol)}: this position was closed '
                           f'outside the app and its exit price could not be read. Its P&L in the app is not real.')
                db.commit()
                return True
            if (nq > 0) != (o.side == 'LONG'):
                _alert(db, user, o, 'exit_opposite', f'{watchpins.bare(o.symbol)}: broker shows a net position '
                       f'of {nq}, opposite to this {o.side} trade. Nothing was sent. Check the FYERS app.')
                _EXIT_REFUSED[o.id] = _time.time()
                return release('EXIT NOT SENT: broker position is on the opposite side')
            qty = min(qty, abs(nq))
    last_left = _last_row_left(db, o, book, positions) if (user_side and close_all) else None
    if user_side:
        # The user's own exit fills NOT yet reflected in this row (one that filled while being cancelled, or moments
        # before the exit began): the book shows them even when the positions read lags - never exit those shares.
        # (Several rows in the stock: allocated once across them, newest first.)
        new = _unabsorbed_share(db, o, book)
        if new > 0:
            capped = min(qty, _remaining(o) - new)
            # SAFETY NET: the count must never leave shares at the broker. Here the user's own exit orders are gone (the
            # cancels above were confirmed) and this is a fresh positions read. If FYERS still holds more in the row's
            # direction than the capped exit would send, on reads at least _ABSORB_CONFIRM_SECONDS apart (a positions
            # read can lag a few seconds - never act on one), the count is wrong: exit what is held, re-sync the count.
            pn = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
            held = None
            if pn is not None:
                nq_ = int(pn.get('net_qty') or 0)
                held = max(0, nq_) if o.side == 'LONG' else max(0, -nq_)
                # ORDER-BOOK VETO: the book already shows every fill, the positions read may lag - both must show more
                # than the capped exit (held = the smaller of the two).
                bh = _book_held(book, o)
                held = min(held, bh) if bh is not None else held
                held = max(0, held - _others_in_stock(db, o))   # other rows in the stock hold their own shares
            if held is not None and held > max(capped, 0):
                now_ = _mono()
                first, last = _ABSORB_MISMATCH.get(o.id, (now_, now_))
                if now_ - last > _ABSORB_GAP_SECONDS:
                    first = now_                           # not back-to-back (e.g. an old sighting): start again
                _ABSORB_MISMATCH[o.id] = (first, now_)
                if now_ - first >= _ABSORB_CONFIRM_SECONDS:
                    _ABSORB_MISMATCH.pop(o.id, None)
                    qty = min(_remaining(o), held)
                    u_now = _user_exit_fills(book, o, _open_legs(db, o.user_id))
                    db.query(Order).filter(Order.id == o.id).update({'user_fills_absorbed': u_now},
                                                                    synchronize_session=False)
                    db.commit(); db.refresh(o, ['user_fills_absorbed'])
                    _alert(db, user, o, 'absorb_mismatch', f'{watchpins.bare(o.symbol)}: the app\'s count of your own '
                           f'FYERS sales did not match FYERS, which still holds {held} shares of this position; the '
                           f'app closed the rest ({qty}).')
                    capped = qty
            else:
                _ABSORB_MISMATCH.pop(o.id, None)
            qty = capped
            if last_left is not None:
                qty = last_left                    # the stock's last row sells all FYERS still holds in it
            if qty <= 0:
                _alert(db, user, o, 'exit_user_filled', f'{watchpins.bare(o.symbol)}: your own FYERS order(s) sold the '
                       f'rest of this position while it was being closed. Nothing more was sent.')
                # (The count is on the row: a retry - square-off again - measures the same way and sends nothing.)
                return release('EXIT NOT SENT: closed by your own FYERS orders', own_orders=True)
    if last_left is not None and last_left > qty:
        qty = last_left                            # (no cap) the stock's last row sells all FYERS still holds in it
    if user_side:
        # Defence in depth: a one-book exit never sends more than today's order book says is held in the stock, less
        # what the user's OTHER open rows in it still hold and have not exited (their own exits' fills are in the book).
        bh = _book_held(book, o)
        # Skipped while the book lags this row: its own entry fill not listed yet, or the fill too recent to trust.
        ent = (book or {}).get(o.broker_order_id) if o.broker_order_id else None
        if ent is None or int(ent.get('filled_qty') or 0) < int(o.qty or 0) or \
                (o.filled_at and (datetime.utcnow() - o.filled_at).total_seconds() < _POSITION_LAG_SECONDS):
            bh = None
        if bh is not None:
            # (each other row's part after the user's unabsorbed sales are allocated, newest first, as for this one)
            # (fills of their own stop/target/exit legs not booked yet are already out of the book's holding; an
            # exit still unconfirmed is found by its tag)
            def _tag_exits(x):
                if x.exit_order_id not in (_EXIT_WANTED, _EXIT_UNCONFIRMED):
                    return 0
                return sum(int(v.get('filled_qty') or 0) for v in book.values()
                           if str(v.get('tag') or '').startswith(f'rr{x.id}x'))
            others = sum(max(0, _remaining(x) - max(0, _unabsorbed_share(db, x, book)) - _leg_fills(x, book)[0]
                             - _tag_exits(x))
                         for x in _stock_rows(db, o) if x.id != o.id and x.side == o.side)
            if qty > max(0, bh - others):
                qty = max(0, bh - others)
                if qty <= 0:
                    return release('EXIT NOT SENT: the order book shows nothing left to sell')
    if qty > _remaining(o):
        _note_once(o, f'CLOSE-ALL EXTRA {qty - _remaining(o)}')   # shares of the user's own, sold with the last row
    # SEND claim: only the process whose UPDATE flips WANTED -> SENT may place the order. The clock for an
    # unconfirmed exit starts HERE, at the real send.
    attempt = int(o.exit_attempt or 0) + 1
    won = (db.query(Order).filter(Order.id == o.id, Order.status == 'open', Order.exit_order_id == _EXIT_WANTED)
           .update({'exit_order_id': _EXIT_UNCONFIRMED, 'exit_sent_at': datetime.utcnow(),
                    'exit_attempt': attempt}, synchronize_session=False))
    db.commit()
    db.refresh(o)
    if not won:
        return bool(o.exit_order_id)
    try:
        o.exit_order_id = square_off_live(app_id, token, symbol=_fy_symbol(o.symbol), side=o.side, qty=qty,
                                          order_tag=_exit_tag(o, attempt))
    except BrokerUncertain:
        pass                            # stays SENT-UNCONFIRMED: _sync_live finds it by tag
    except OrderError as e:
        _alert(db, user, o, 'exit_failed', f'{watchpins.bare(o.symbol)}: the exit order ({reason}) was refused: '
               f'{str(e)[:80]}. The position is still open; the stop is being put back.')
        _EXIT_REFUSED[o.id] = _time.time()
        _exit_resolved(o)
        return release('EXIT FAILED', f': {str(e)[:50]}')
    db.commit()
    return True


_PART_CLOSE_SEEN: dict = {}     # order id -> shares short at the broker seen on the previous pass (manual part-close)


# ============================================================================================================
# ONE BOOK (owner's decision 2026-12-16): the FYERS intraday account is one book. Every cash-equity INTRADAY
# position, whoever placed it, is managed, shown and squared off by the platform; P&L is FYERS's.
#   * shares the user ADDS in FYERS to a position the platform holds are merged into that row (qty, FYERS's
#     average price); its stop/target then cover the whole position;
#   * a position the user OPENS in FYERS is adopted as a row (source 'fyers'), with the user's own stop/target
#     orders for it adopted as its legs - or, with no stop, a default stop at 0.5 x the stock's daily ATR;
#   * square-off and the daily loss limit close every row, so FYERS-placed positions too.
# Detection is conservative: a difference between FYERS's net position and the platform's rows must be seen on
# two DIFFERENT positions snapshots, nothing of the platform's may be in flight in that stock (`_manual_positions`
# leaves those out), and a fresh positions read must agree before anything is merged or adopted. An empty or
# incomplete positions reply never adopts or closes anything. Per user: `fyers_one_book` on My settings, defaulting to
# config.json (ON there, by the owner's choice); the CODE fallback is off (config.json unreadable or without the key).
# ============================================================================================================
_UNKNOWN_HOLD: dict = {}        # leg id -> passes it was left alone with its size unknown and the holding unreadable
_UNKNOWN_HOLD_PASSES = 6        # ~30 s of passes, then the leg is sized to the row
_HELD_RAISE: dict = {}          # leg id -> size we cut a user's over-raise to (still the user's raise, kept while held)
_COVER_ALERTS: set = set()      # (order id, what) the user's own orders over-cover: told once by _sync_open
_CAP_ZERO: dict = {}            # order id -> consecutive passes FYERS listed nothing left to cover (a single read never cancels)
_COVERED_BY_USER: set = set()   # order ids whose whole stop is the user's own orders: normal sync cadence
_BOOK_URGENT: set = set()       # user ids to sync on the very next pass (a user exit order just filled)
# Legs the ORDER SOCKET cancelled because their partner leg reported FILLED (order_ws.apply_order_event):
# sibling order id -> (partner order id, _mono() when cancelled). See _socket_oco_hold.
_SOCKET_OCO: dict = {}
_SOCKET_OCO_HOLD_SECONDS = 60
_USER_FILL_SEEN: dict = {}      # broker id -> filled qty seen on a user's exit order
_ABSORB_MISMATCH: dict = {}     # order id -> (first, last) monotonic time FYERS held more than the count let an exit send
_ABSORB_CONFIRM_SECONDS = 15.0  # ...confirmed only on back-to-back reads spanning at least this long
_ABSORB_GAP_SECONDS = 30.0      # sightings further apart than this are not back-to-back: the first restarts (a pass
                                # is 5 s of sleep + its own time; the ORDER-BOOK VETO is the guard against stale reads)
_CLOSE_ALL_REASONS = ('square_off', 'killswitch', 'loss_limit')   # exits that close every row of the user
_REDRIVE_AT: dict = {}          # order id -> when its exit last ended "closed by your own FYERS orders" (re-claim pacing)
_REDRIVE_SECONDS = 10.0         # ...such a row is re-claimed at most this often (< _ABSORB_GAP_SECONDS: the net still runs)


def _mono() -> float:
    import time
    return time.monotonic()


def _traded_today(o: Order, book: dict) -> bool:
    """This row's stock was traded on the account today: its own entry order is in today's order book, or the book has
    any intraday fill in the stock (an ADOPTED position can have no entry order id). FYERS lists every stock traded
    today in the positions reply, so such a stock MISSING from a reply means the reply is incomplete - never "flat"."""
    return bool(o.broker_order_id and o.broker_order_id in (book or {})) or _book_held(book, o) is not None


def _book_held(book: dict, o: Order):
    """What today's ORDER BOOK says is held in this row's stock and direction: the signed sum of filled quantities over
    every intraday (INTRADAY/CO/BO) order in it - the app's and the user's, any status (a cancelled order keeps its
    fills), BUY + / SELL -. Delivery (CNC/MTF) is left out; an intraday position never carries over from an earlier
    day, so today's book is all of it. None when the book has no fills in the stock."""
    sym = watchpins.bare(o.symbol)
    net, seen = 0, False
    for v in (book or {}).values():
        if watchpins.bare(str(v.get('symbol') or '')) != sym:
            continue
        if str(v.get('product') or 'INTRADAY').upper() not in ('INTRADAY', 'CO', 'BO'):
            continue
        f = int(v.get('filled_qty') or 0)
        if f:
            seen = True
            net += f if int(v.get('side') or 0) == 1 else -f
    if not seen:
        return None
    return max(0, net) if o.side == 'LONG' else max(0, -net)
_ROW_LEGS: dict = {}            # user id -> broker ids of every open live row's stop/target (this pass)
_BOOK_SEEN: dict = {}           # (user id, bare symbol) -> (signed shares not in the book, snapshot ts) last seen


_BOOK_FLAG: dict = {}           # user id -> ((two-way sync on?, opposite-stop rule), monotonic time read) - per pass
_BOOK_FLAG_TTL = 10.0
_CFG_LAST: dict = {}            # setting -> the last config.json value read successfully (a file caught mid-write keeps it)


_CFG_FALLBACK = {'fyers_one_book': False, 'fyers_opposite_stop_rule': 'stop'}


def _cfg_defaults() -> dict:
    """The one-book settings' defaults from config.json, read ONCE per call. A read that fails keeps the last good
    values, else the CODE fallback (two-way sync: off; the opposite-stop rule: 'stop'). config.json itself sets two-way
    sync ON (the owner's choice); the code fallback only applies when config.json cannot be read or lacks the key."""
    try:
        from radar.utils import load_config
        cfg = load_config()
        v = {'fyers_one_book': bool(cfg.get('fyers_one_book', False)),
             'fyers_opposite_stop_rule': _clean_rule(cfg.get('fyers_opposite_stop_rule', 'stop'))}
    except Exception:
        return dict(_CFG_LAST) if _CFG_LAST else dict(_CFG_FALLBACK)
    _CFG_LAST.update(v)
    return v


def _clean_rule(v) -> str:
    v = str(v or 'stop').lower()
    return v if v in ('stop', 'entry') else 'stop'


def _book_default() -> bool:
    return _cfg_defaults()['fyers_one_book']


def _user_prefs(who):
    """(two-way sync on?, opposite-stop rule) for this user: their own saved settings (My settings), else config.json,
    else the code fallback (off / 'stop'). `who` is a User, an Order (its user) or a user id; resolved once per user every
    ~10 s (one pass), so hot paths cost no extra query - config.json is read only then, too. A read of the user's
    settings that FAILS (a DB hiccup) is never cached and never guessed from config: the last values read for this user
    are used for that call, else (off, 'stop') - a user who turned two-way sync off never gets a one-book pass."""
    import time
    uid = getattr(who, 'user_id', None) if isinstance(who, Order) else getattr(who, 'id', who)
    hit = _BOOK_FLAG.get(uid)
    if hit and time.monotonic() - hit[1] < _BOOK_FLAG_TTL:
        return hit[0]
    try:
        user = who if isinstance(who, User) else None
        if user is None:
            from sqlalchemy.orm import object_session
            sess = object_session(who) if isinstance(who, Order) else None
            user = sess.get(User, uid) if sess is not None else None
            if user is None:
                raise LookupError('user not readable')
        from radar.control import user_settings
        mine = user_settings(user.settings.data if user.settings else None)
    except Exception:
        return hit[0] if hit else (False, 'stop')
    cfg = _cfg_defaults()                              # config.json: read once, on this cache miss only
    flag = bool(mine['fyers_one_book']) if mine.get('fyers_one_book') is not None else cfg['fyers_one_book']
    rule = (_clean_rule(mine['fyers_opposite_stop_rule']) if mine.get('fyers_opposite_stop_rule')
            else cfg['fyers_opposite_stop_rule'])
    _BOOK_FLAG[uid] = ((flag, rule), time.monotonic())
    return flag, rule


def _one_book(who=None) -> bool:
    """Two-way sync ("one book") for this user (see _user_prefs); with no user, the config.json default."""
    if who is None:
        return _book_default()
    return _user_prefs(who)[0]


def _row_book(o: Order) -> bool:
    """One-book handling for an existing row: the user's setting - and ALWAYS for a row adopted from FYERS (source
    'fyers'): that is real money the platform took over, so it keeps its one-book protection until it is closed even
    if the user turns two-way sync off mid-day."""
    return o.source == 'fyers' or bool(getattr(o, 'fyers_merged', 0)) or _one_book(o)


def _book_hours() -> bool:
    """Market day, 09:15-15:31 IST: the only time one book adopts or manages positions placed in FYERS."""
    from radar.utils import is_market_day, now_ist
    now = now_ist()
    return is_market_day(now.date()) and '09:15' <= now.strftime('%H:%M') < '15:31'


def _app_tagged(tag) -> bool:
    t = str(tag or '')
    return t.startswith('rr') or t.startswith('sw')


def _daily_atr_pct(db: Session, sym: str):
    """The stock's 14-day average true range as % of its last close, from the daily bars the swing job keeps
    (SwingBars, no broker call). None when there are too few bars."""
    import json
    from .models import SwingBars
    row = db.get(SwingBars, f'NSE:{watchpins.bare(sym)}-EQ')
    try:
        bars = json.loads(row.bars) if row and row.bars else []
    except ValueError:
        return None
    bars = bars[-15:]
    if len(bars) < 15:
        return None
    trs = []
    for prev, cur in zip(bars, bars[1:]):
        try:
            h, l, pc = float(cur[2]), float(cur[3]), float(prev[4])
        except (TypeError, ValueError, IndexError):
            return None
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    try:
        last = float(bars[-1][4])
    except (TypeError, ValueError, IndexError):
        return None
    return round(100.0 * (sum(trs) / len(trs)) / last, 4) if last > 0 else None


def _default_stop(db: Session, sym: str, side: str, ref: float):
    """0.5 x daily ATR from `ref` (owner's choice), on the losing side; 1% when the ATR is unknown.
    Returns (stop, how)."""
    atr = _daily_atr_pct(db, sym)
    pct, how = ((0.5 * atr, f'0.5 x daily ATR ({atr:.2f}%)') if atr else (1.0, 'ATR unknown: 1%'))
    from .broker_orders import _tick
    dist = float(ref) * pct / 100.0
    raw = float(ref) - dist if side == 'LONG' else float(ref) + dist
    return _tick(raw, f'NSE:{watchpins.bare(sym)}-EQ'), how


def _user_protective_orders(book: dict, sym: str, side: str, exclude: set) -> tuple[list, list]:
    """The user's own WORKING exit orders in FYERS for a `side` position in `sym` (untagged, opposite direction):
    (stops [type 3/4], targets [type 1 limit]) as [(broker id, row)]."""
    exit_side = -1 if side == 'LONG' else 1
    stops, targets = [], []
    for bid, v in book.items():
        if bid in exclude or v.get('status') != 'pending' or _app_tagged(v.get('tag')):
            continue
        if watchpins.bare(str(v.get('symbol') or '')) != sym or int(v.get('side') or 0) != exit_side:
            continue
        if str(v.get('product') or 'INTRADAY').upper() != 'INTRADAY':
            continue                                 # a CO / BO order's legs belong to that position (audit L-A8)
        if v.get('type') in (3, 4):
            stops.append((bid, v))
        elif v.get('type') == 1:
            targets.append((bid, v))
    return stops, targets


def _mirror_manual_working(user_id, book: dict, legs: set, held: dict | None = None) -> None:
    """Show the user's own UNFILLED intraday orders placed in FYERS under Working orders (read-only; they become
    rows once they fill). Stored for the web pod - no broker call there."""
    items = []
    for bid, v in book.items():
        sym = str(v.get('symbol') or '')
        if v.get('status') != 'pending' or _app_tagged(v.get('tag')) or bid in legs:
            continue
        if not (sym.startswith('NSE:') and sym.endswith('-EQ')):
            continue
        if str(v.get('product') or 'INTRADAY').upper() not in ('INTRADAY', 'CO', 'BO'):
            continue
        typ = v.get('type')
        price = v.get('limit_price') if typ in (1, 4) else (v.get('stop_price') if typ == 3 else None)
        pos_side = (held or {}).get(watchpins.bare(sym))
        is_exit = bool(pos_side) and int(v.get('side') or 0) == (-1 if pos_side == 'LONG' else 1)
        items.append({'id': f'fyers-{bid}', 'broker_order_id': bid, 'symbol': sym,
                      'side': 'LONG' if int(v.get('side') or 0) == 1 else 'SHORT',
                      'qty': int(v.get('qty') or 0) - int(v.get('filled_qty') or 0), 'entry': price,
                      'stop_price': v.get('stop_price') if typ in (3, 4) else None,
                      'type': {1: 'limit', 2: 'market', 3: 'stop', 4: 'stop-limit'}.get(typ, str(typ)),
                      'status': 'pending', 'mode': 'live', 'source': 'fyers', 'readonly': True,
                      'product': str(v.get('product') or 'INTRADAY').upper(),
                      'kind': 'exit' if is_exit else 'entry'})
    try:
        from .broker_orders import set_manual_working
        set_manual_working(user_id, items)
    except Exception:
        pass


def _sync_book(db: Session, user: User, app_id, token, book: dict, snap: dict | None, get_net) -> int:
    """Merge shares added in FYERS into the platform's rows and adopt positions opened in FYERS (see ONE BOOK
    above). Returns the number of rows changed or created."""
    open_rows = db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                       Order.status == 'open').all()
    legs = {getattr(o, a) for o in open_rows for a in ('stop_order_id', 'target_order_id') if getattr(o, a)}
    try:
        return _sync_book_positions(db, user, app_id, token, book, snap, get_net, open_rows, legs)
    finally:
        now_open = db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.status == 'open').all()
        legs |= {getattr(o, a) for o in now_open for a in ('stop_order_id', 'target_order_id') if getattr(o, a)}
        _mirror_manual_working(user.id, book, legs, {watchpins.bare(o.symbol): o.side for o in now_open})


def _another_users_trade(db, user, sym, book) -> bool:
    """A FYERS position filled by an app-tagged order (rr<id>) that is ANOTHER platform user's order: two logins on one
    FYERS account. Never adopt it - that login manages it (adopting would double its stops and square-off)."""
    import re
    for v in book.values():
        if watchpins.bare(str(v.get('symbol') or '')) != sym or not int(v.get('filled_qty') or 0):
            continue
        m = re.search(r'rr(\d+)', str(v.get('tag') or ''))
        if m:
            other = db.get(Order, int(m.group(1)))
            if other is not None and other.user_id != user.id:
                return True
    return False


def _cover_order_net(book: dict, sym: str) -> int:
    """The signed net of today's cover / bracket order (productType CO / BO) fills in this stock (+ long, - short):
    a position FYERS holds with its own stop, which the platform never adopts or merges (audit L-A8)."""
    return sum(int(v.get('filled_qty') or 0) * int(v.get('side') or 0) for v in (book or {}).values()
               if watchpins.bare(str(v.get('symbol') or '')) == sym
               and str(v.get('product') or '').upper() in ('CO', 'BO'))


def _cancel_orb_limits_beside_hand(db, user, sym: str) -> bool:
    """A hand position in FYERS in a stock where an ORB limit of ours is still resting: the owner holds it by hand, so
    the platform never enters it - the limit is cancelled (live: FYERS is asked, throttled; the row follows the order
    book). The hand position is adopted only after that, on a later pass, so a fill of the limit that raced the cancel
    is booked on its own row first and never counted as the owner's shares. True while such a limit exists."""
    rest = [o for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                              Order.status == 'pending').all()
            if _orb_limit(o) and watchpins.bare(o.symbol) == sym]
    if not rest:
        return False
    for o in rest:
        if _pass_must_stop():
            break
        if o.broker_order_id:
            _cancel_orb_limit_live(db, user, o, 'you hold this stock by hand in FYERS')
        _alert(db, user, o, 'orb_limit_hand_position',
               f'{sym}: you opened a position in FYERS by hand, so the platform\'s resting ORB limit order '
               f'({o.side} @ {o.entry}) is being cancelled. Your position will be protected with a stop.')
    return True


def _sync_book_positions(db, user, app_id, token, book, snap, get_net, open_rows, legs) -> int:
    if not snap or snap.get('eq_net') is None:
        return 0
    manual = _manual_positions(db, user, snap)
    ts = snap.get('ts')
    for key in [k for k in _BOOK_SEEN if k[0] == user.id and k[1] not in manual]:
        _BOOK_SEEN.pop(key, None)
    changed = 0
    for sym, m in manual.items():
        key = (user.id, sym)
        prev = _BOOK_SEEN.get(key)
        if not prev or prev[0] != m:
            _BOOK_SEEN[key] = (m, ts)                # first sighting: confirm on a NEWER snapshot
            continue
        if prev[1] == ts:
            continue                                 # the same snapshot again: not a second look
        rows = [o for o in open_rows if watchpins.bare(o.symbol) == sym]
        # Shares a resting leg of ours has already sold (part-filled, not booked on the row yet) are counted
        # explicitly, so an addition is merged at its true size instead of waiting for that leg to finish.
        unbooked = sum(int((book.get(getattr(o, a)) or {}).get('filled_qty') or 0) * (1 if o.side == 'LONG' else -1)
                       for o in rows for a in ('stop_order_id', 'target_order_id')
                       if getattr(o, a) and (book.get(getattr(o, a)) or {}).get('status') == 'pending')
        positions = get_net()                        # a fresh read must agree before anything is changed
        row = (positions or {}).get(sym) if positions is not None else None
        if row is None:
            continue                                 # unknown / not listed: never adopt on an empty reply
        app_net = sum(_remaining(o) * (1 if o.side == 'LONG' else -1) for o in rows) - unbooked
        add = int(row.get('net_qty') or 0) - app_net
        if add not in (m, m + unbooked) or not add or (add > 0) != (m > 0):
            _BOOK_SEEN.pop(key, None)
            continue
        m = add
        _BOOK_SEEN.pop(key, None)
        cov = _cover_order_net(book, sym)
        if cov:
            # An OPEN cover / bracket order position (CO, BO): FYERS itself holds its stop, and the platform's exits are
            # INTRADAY orders that would open a second position instead of closing it (audit L-A8). Only its part of
            # the stock's net is left alone; an INTRADAY part beside it is adopted / merged as usual.
            from types import SimpleNamespace
            from radar.utils import now_ist
            _alert(db, user, SimpleNamespace(id=f'cobo-{user.id}-{sym}-{now_ist().date().isoformat()}'), 'book_cover_order',
                   f'{sym}: a position placed in FYERS as a cover/bracket order ({cov:+d}) is open. The platform does NOT '
                   f'manage it: no stop from the platform, not closed at square-off or by the daily loss limit. FYERS '
                   f'holds its own stop; manage it in the FYERS app.')
            m -= cov
            if not m:
                continue
        side = 'LONG' if m > 0 else 'SHORT'
        try:
            avg = float(row.get('net_avg') or (row.get('buy_avg') if m > 0 else row.get('sell_avg')) or 0) or None
        except (TypeError, ValueError):
            avg = None
        if not rows and _another_users_trade(db, user, sym, book):
            continue                                 # the platform's own trade for ANOTHER login on this account
        if _cancel_orb_limits_beside_hand(db, user, sym):
            continue                                 # adopted on a later pass, once the limit row followed the book
        if not rows:
            changed += _adopt_position(db, user, sym, side, abs(m), avg, book, legs, ltp=row.get('last_price'),
                                       app_id=app_id, token=token)
        elif any(o.side != side or o.exit_order_id for o in rows):
            continue                                 # a sale against the row / an exit: _sync_open settles it first
        elif len(rows) == 1:
            if _another_users_trade(db, user, sym, book):
                continue                             # another login's order on this account: never this row's shares
            changed += _merge_into_row(db, user, app_id, token, rows[0], abs(m), avg, book)
        else:
            from types import SimpleNamespace
            from radar.utils import now_ist
            _alert(db, user, SimpleNamespace(id=f'book-{user.id}-{sym}-{now_ist().date().isoformat()}'), 'book_unclear',
                   f'{sym}: FYERS holds {int(row.get("net_qty") or 0)} but the platform cannot tell which of its '
                   f'positions the difference belongs to. Check the FYERS app.')
    if changed:
        db.commit()
    return changed


def _merge_into_row(db: Session, user: User, app_id, token, o: Order, add: int, avg, book: dict) -> int:
    """Shares the user bought (sold short) in FYERS on top of a platform position: the row now holds them too, at
    FYERS's average price for the whole position. Nothing at the broker is cancelled here: the platform's legs are
    sized each pass to what is held MINUS what the user's own working exit orders for this stock already cover
    (`_user_cover`), so the total never exceeds the holding and the user's orders are never cancelled under them."""
    before = _remaining(o)
    # What the added shares really cost (their own fills), worked out BEFORE the row changes. FYERS's average for the
    # position is a DAY average - it blends in earlier, closed trades in the stock - so it is only the fallback.
    cost = None
    if o.fill_price is not None and not _has_flag(o, 'A') and (o.source != 'fyers' or _entry_proven(o)):
        try:                                           # (else nothing exact to average with: no trade-book read)
            cost = _lot_cost(db, user, watchpins.bare(o.symbol), o.side, int(add), book, app_id, token)
        except Exception:
            cost = None
    q0 = int(o.qty or 0)
    o.qty = q0 + int(add)
    o.user_fills_absorbed = _user_exit_fills(book, o, _open_legs(db, o.user_id))   # all in FYERS's net now
    o.fyers_merged = 1                                 # FYERS-placed shares in it: one-book handling until it closes
    if cost is not None:
        # Same maths as _absorb_added_at_close: the quantity-weighted average of the row's own price and the added
        # shares'; a part booked earlier is re-based to it, so the row's total equals FYERS's realised P&L.
        p0, booked = float(o.fill_price), int(o.booked_qty or 0)
        avg = (p0 * q0 + float(cost) * int(add)) / (q0 + int(add))
        if booked:
            o.booked_pnl = round(float(o.booked_pnl or 0.0) + (p0 - avg) * booked * (1 if o.side == 'LONG' else -1), 2)
        o.fill_price = avg
        if not _has_flag(o, 'A'):
            _set_flag(o, 'F')
    else:
        _set_flag(o, 'A')
        if avg:
            if int(o.booked_qty or 0):
                _note_once(o, 'P&L BASIS', ': FYERS average after part closes - approximate')
            o.fill_price = float(avg)
        _note_once(o, 'ENTRY APPROXIMATE', ': FYERS day average')
    _note_once(o, 'FYERS-PLACED QTY', f': +{add} added in FYERS')
    from types import SimpleNamespace
    _alert(db, user, SimpleNamespace(id=f'{o.id}-q{o.qty}'), 'book_merge',
           f'{watchpins.bare(o.symbol)}: the {add} shares you added in FYERS are now part of this position '
           f'({before} -> {_remaining(o)}). Its stop and target cover everything your own FYERS exit orders for '
           f'this stock (if any) do not; those orders are left as they are.')
    decision_log.fyers_merge(db, o, add, avg, before, book)   # pure recording; never raises
    return 1


def _opposite_stop_rule(who=None) -> str:
    """How a working stop order on the EXIT side of a FYERS-placed position is read - the user's own setting
    `fyers_opposite_stop_rule` (My settings), else config.json, else 'stop':
    'stop' - it is the position's stop when it is the only stop order and no bigger than the holding;
    'entry' - never: it is the user's entry order (e.g. a breakdown short), left alone."""
    if who is None:
        return _cfg_defaults()['fyers_opposite_stop_rule']
    return _user_prefs(who)[1]


def _stop_side_marketable(side: str, limit, ltp) -> bool:
    """A LIMIT exit priced through the market (a triggered stop shows as one): not a target."""
    try:
        limit, ltp = float(limit or 0), float(ltp or 0)
    except (TypeError, ValueError):
        return True
    if not (limit and ltp):
        return True
    return limit <= ltp if side == 'LONG' else limit >= ltp


def _clamp_stop(sym: str, side: str, stop: float, ltp):
    """A stop already at/through the last price would trigger at once or be refused: move it just beyond the price
    (max(1 tick, 0.1%)). Returns (stop, clamped?)."""
    from .broker_orders import _tick, tick_size
    try:
        ltp = float(ltp or 0)
    except (TypeError, ValueError):
        ltp = 0.0
    if ltp <= 0 or stop is None:
        return stop, False
    fy = f'NSE:{watchpins.bare(sym)}-EQ'
    buf = max(tick_size(fy), ltp * 0.001)
    if side == 'LONG' and stop >= ltp - buf / 2:
        new = _tick(ltp - buf, fy)
        return (new if new < ltp else round(new - tick_size(fy), 2)), True
    if side == 'SHORT' and stop <= ltp + buf / 2:
        new = _tick(ltp + buf, fy)
        return (new if new > ltp else round(new + tick_size(fy), 2)), True
    return stop, False


def _planned_levels(db: Session, user: User, book: dict, sym: str, side: str, qty: int, cost, ref: float) -> tuple:
    """(stop, target, saved stop NOT used) - the levels the owner set in the app for the FYERS entry order(s) that ARE the `qty` shares being adopted.
    An earlier order in the stock - its position long closed - must never lend its levels to this one, so they are used
    only when it is certain which orders these shares came from:
      * the user's entry-side fills in the stock today, less the orders earlier rows were made from, add up to exactly
        these shares; or
      * exactly one such order filled this many shares at this lot's proven price (`cost`).
    Otherwise the newest order's saved stop is used when it is nearer the price than the default stop at `ref` (the
    quantity was allowed on the strength of it, so the risk must never end up larger), and no target. Several orders in one lot: the stop nearest the price - counting the
    default for an order without one, as the app showed it - and the newest order's target."""
    from .models import FyersOrderPlan
    buy = 1 if side == 'LONG' else -1
    taken = {str(b) for (b,) in db.query(Order.broker_order_id).filter(
        Order.user_id == user.id, Order.mode == 'live', Order.broker_order_id.isnot(None)).all()}
    fills = [(str(bid), int(v.get('filled_qty') or 0), float(v.get('traded_price') or 0)) for bid, v in book.items()
             if str(bid) not in taken and watchpins.bare(str(v.get('symbol') or '')) == sym and int(v.get('filled_qty') or 0)
             and int(v.get('side') or 0) == buy and not _app_tagged(v.get('tag'))
             and str(v.get('product') or 'INTRADAY').upper() == 'INTRADAY']
    if not fills:
        return None, None, None
    sure = True
    if sum(f for _, f, _ in fills) != int(qty):
        match = [x for x in fills if cost is not None and x[1] == int(qty) and abs(x[2] - float(cost)) <= 0.011]
        sure = len(match) == 1
        fills = match if sure else [max(fills, key=lambda x: (len(x[0]), x[0]))]
    try:
        plans = {p.broker_order_id: p for p in db.query(FyersOrderPlan).filter(
            FyersOrderPlan.user_id == user.id, FyersOrderPlan.broker_order_id.in_([x[0] for x in fills])).all()}
    except Exception as e:                               # never a reason to leave a position without its default stop
        print(f'[order-engine] planned stop not read for user {user.id}: {type(e).__name__}')
        return None, None, None
    if not sure:
        mine = plans[fills[0][0]].stop if fills[0][0] in plans else None
        if not mine:
            return None, None, None
        std = _default_stop(db, sym, side, ref)[0]
        nearer = std < mine < ref if side == 'LONG' else std > mine > ref
        return (mine, None, None) if nearer else (None, None, mine)
    stops = [plans[b].stop for b, _, _ in fills if b in plans and plans[b].stop]
    if stops and len(stops) < len(fills):
        stops += [_default_stop(db, sym, side, px)[0] for b, _, px in fills if px and not (b in plans and plans[b].stop)]
    newest = max(fills, key=lambda x: (len(x[0]), x[0]))[0]
    return ((max(stops) if side == 'LONG' else min(stops)) if stops else None,
            plans[newest].target if newest in plans else None, None)


def _adopt_position(db: Session, user: User, sym: str, side: str, qty: int, avg, book: dict, legs: set,
                    ltp=None, app_id=None, token=None) -> int:
    """A position opened in FYERS becomes a platform row (source 'fyers'). The user's own exit orders become its legs
    only when unambiguous: the ONLY stop-type exit order (rule 'stop') / the ONLY limit exit order, each unfilled,
    no bigger than the holding and (target) not priced through the market. Every other exit order of theirs is left
    untouched and the platform's legs cover only what those do not (`_user_cover`). With no stop of their own, a
    default stop (0.5 x daily ATR, clamped beyond the last price) is placed by the next pass's leg logic."""
    buy = 1 if side == 'LONG' else -1
    fills = sorted((bid for bid, v in book.items() if watchpins.bare(str(v.get('symbol') or '')) == sym
                    and v.get('status') == 'filled' and not _app_tagged(v.get('tag'))
                    and int(v.get('side') or 0) == buy), key=lambda b: str(b))
    # The entry price is what THESE shares cost (the user's own fills, by exclusion - `_lot_cost`). FYERS's average is
    # a day average that blends in earlier trades in the stock: used only when the fills do not prove the price, and
    # the row then says so. Either way the position is adopted NOW - its protection never waits for a price.
    try:
        cost = _lot_cost(db, user, sym, side, int(qty), book, app_id, token)
    except Exception:
        cost = None
    try:
        last = float(ltp or 0) or None
    except (TypeError, ValueError):
        last = None
    approx = None if cost is not None else ('FYERS day average' if avg else 'last price')
    avg = cost if cost is not None else (avg or last)
    if not avg:
        return 0                                     # no price at all from FYERS: wait for a reply that has one
    o = Order(user_id=user.id, symbol=sym, side=side, qty=int(qty), entry=float(avg), fill_price=float(avg),
              status='open', order_type='market', mode='live', sim=0, source='fyers',
              broker_order_id=fills[-1] if fills else None, filled_at=datetime.utcnow(),
              price_flags='A' if approx else 'F',
              note='Placed in FYERS; managed by the platform (one book).'
                   + (f' [ENTRY APPROXIMATE: {approx}]' if approx else ''))
    stops, targets = _user_protective_orders(book, sym, side, legs)

    def clean(v):
        return int(v.get('filled_qty') or 0) == 0 and int(v.get('qty') or 0) <= int(qty)
    left = []
    if len(stops) == 1 and _opposite_stop_rule(user) == 'stop' and clean(stops[0][1]):
        bid, v = stops[0]
        o.stop_order_id, o.stop = bid, float(v.get('stop_price') or 0) or None
    else:
        left += stops
    if len(targets) == 1 and clean(targets[0][1]) and \
            not _stop_side_marketable(side, targets[0][1].get('limit_price'), ltp):
        bid, v = targets[0]
        o.target_order_id, o.target, o.target_locked = bid, float(v.get('limit_price') or 0) or None, 1
    else:
        left += targets
    how = clamped = None
    plan_stop, plan_target, unused = _planned_levels(db, user, book, sym, side, int(qty), cost,
                                                     float(last) if (approx and last) else float(avg))
    if plan_target and not o.target and not targets and not _stop_side_marketable(side, plan_target, last or avg):
        o.target, o.target_locked = plan_target, 1       # set by the owner in the app while the order was waiting
    basis = float(last) if (approx and last) else float(avg)
    if plan_stop and ((plan_stop >= basis) if side == 'LONG' else (plan_stop <= basis)):
        unused, plan_stop = plan_stop, None              # the order was re-priced past it in FYERS: no longer a stop
    if not o.stop and plan_stop:
        o.stop_order_id = None
        o.stop, clamped = _clamp_stop(sym, side, plan_stop, ltp)
        how = 'the stop you set in the app'
    if not o.stop:
        o.stop_order_id = None
        # From the true entry; with only an approximate entry, from the LAST PRICE (a day average can sit far from
        # the market: the stop would land on the wrong side or be clamped to 0.1% from the price).
        o.stop, how = _default_stop(db, sym, side, float(last) if (approx and last) else float(avg))
        o.stop, clamped = _clamp_stop(sym, side, o.stop, ltp)
    o.init_stop = o.stop
    db.add(o)
    db.flush()
    o.user_fills_absorbed = _user_exit_fills(book, o, _open_legs(db, user.id))   # so far: all in its quantity
    if how:
        _note_once(o, 'YOUR STOP' if plan_stop else 'DEFAULT STOP', f': {o.stop:g} ({how}{"; moved beyond the last price" if clamped else ""})')
    extra = (f' A stop at {o.stop:g} ({how}) is being placed.' if how and plan_stop
             else f' It had no stop of its own in FYERS, so a stop at {o.stop:g} ({how}) is being placed.' if how
             else f' Your FYERS stop at {o.stop:g} is now its stop: the platform manages it from here (its size '
                  f'follows the position; change its price in FYERS or the app).')
    if unused and how:
        extra += (f' The stop you had set in the app ({unused:g}) was NOT used: it was on the wrong side of the entry, or your '
                  f'trades in this stock today could not be told apart. Change the stop on the position if you want another level.')
    if clamped:
        extra += f' (The price had already passed the default level, so the stop is set just beyond {float(ltp):g}.)'
    if left:
        desc = ', '.join(f"{v.get('qty')}@{v.get('stop_price') or v.get('limit_price')}" for _, v in left)
        extra += (f' Your other FYERS order(s) for this stock ({desc}) are left untouched; the platform\'s stop and '
                  f'target cover only what they do not (an order bigger than the holding is treated as yours).')
    if approx:
        extra += (f' Its entry price is APPROXIMATE ({approx}): your earlier trades in this stock today could not be '
                  f'told apart from this one, so this trade\'s P&L in the app is approximate - FYERS has the real figure.')
    _alert(db, user, o, 'book_adopt', f'{sym}: your {side} {qty} placed in FYERS is now managed by the platform '
           f'(entry {float(avg):g}; closed at square-off with everything else).' + extra)
    decision_log.fyers_adopt(db, o, book, fills, ltp)   # pure recording; never raises
    return 1


def _user_exit_fills(book: dict, o: Order, exclude: set = frozenset()) -> int:
    """Shares the USER's own exit-side orders (untagged, intraday) have filled today in this row's stock, per the
    order book (any status: a cancelled order keeps its fills)."""
    sym = watchpins.bare(o.symbol)
    exit_side = -1 if o.side == 'LONG' else 1
    mine = set(exclude) | {o.stop_order_id, o.target_order_id, o.exit_order_id}
    return sum(int(v.get('filled_qty') or 0) for bid, v in book.items()
               if bid not in mine and not _app_tagged(v.get('tag'))
               and watchpins.bare(str(v.get('symbol') or '')) == sym and int(v.get('side') or 0) == exit_side
               and str(v.get('product') or 'INTRADAY').upper() in ('INTRADAY', 'CO', 'BO'))


def _open_legs(db: Session, user_id) -> set:
    """Broker ids of the stop/target legs of the user's live rows - open ones as they are NOW (a leg just detached and
    booked is no longer one: its fills then count as the user's own and are absorbed), and rows CLOSED TODAY (an
    adopted user stop that closed its row filled for THAT row - never the user's sale for another row in the stock;
    a closed row keeps its leg ids)."""
    from datetime import timezone as _tz
    from radar.utils import IST, now_ist
    d = now_ist().date()
    day0 = datetime(d.year, d.month, d.day, tzinfo=IST).astimezone(_tz.utc).replace(tzinfo=None)
    return {getattr(x, a) for x in db.query(Order).filter(
                Order.user_id == user_id, Order.mode == 'live',
                (Order.status == 'open') | ((Order.status == 'closed') & (Order.closed_at >= day0))).all()
            for a in ('stop_order_id', 'target_order_id') if getattr(x, a)}


def _absorbed(db: Session, o: Order, book: dict, legs: set | None = None) -> int:
    """The user's exit fills already reflected in this row (orders.user_fills_absorbed). A row without the count yet (a
    row from before the column, or an app row seen for the first time with one book on) gets it from the order book now
    - with a CONDITIONAL update, so two processes can never overwrite each other's value."""
    if o.user_fills_absorbed is not None:
        return int(o.user_fills_absorbed)
    v = _user_exit_fills(book, o, _open_legs(db, o.user_id))   # legs as they are NOW (never a pass-start copy)
    db.query(Order).filter(Order.id == o.id, Order.user_fills_absorbed.is_(None)).update(
        {'user_fills_absorbed': v}, synchronize_session=False)
    db.commit()
    db.refresh(o, ['user_fills_absorbed'])
    return int(o.user_fills_absorbed if o.user_fills_absorbed is not None else v)


def _absorb_more(o: Order, n: int) -> None:
    """`n` more of the user's exit fills are now reflected in the row (a manual part-close booked, or a user order
    adopted as a leg booked). An immediate atomic UPDATE col = col + n (several increments in one pass all count; two
    processes never overwrite each other), then the value is read back. NULL stays NULL (counted on first sight)."""
    from sqlalchemy.orm import object_session
    db = object_session(o)
    if not n or db is None or getattr(o, 'id', None) is None:
        return
    db.query(Order).filter(Order.id == o.id, Order.user_fills_absorbed.isnot(None)).update(
        {'user_fills_absorbed': Order.user_fills_absorbed + int(n)}, synchronize_session=False)
    db.refresh(o, ['user_fills_absorbed'])


def _absorb_user_sale(db: Session, o: Order, book: dict, n: int) -> None:
    """A manual part-close of `n` shares was booked: count as absorbed only the user's exit fills the book shows that
    are not counted yet - min(n, U - absorbed). (A first-sight count may already include them; a shortfall that was
    not an untagged user fill - e.g. one of our own legs racing the read - must not be counted at all.)"""
    if o.user_fills_absorbed is None:
        return                                         # counted from the book on first sight, which includes it
    u = _user_exit_fills(book, o, _open_legs(db, o.user_id))
    _absorb_more(o, min(int(n), max(0, u - _absorbed(db, o, book))))


def _fill_driven(o: Order, book: dict, legs: set = frozenset()) -> bool:
    """One book: the order book itself shows user exit fills in this stock that the row has not absorbed yet - evidence
    from FYERS's fills, not from a (possibly lagging) positions read, so the row's age does not matter."""
    if not _row_book(o) or o.mode != 'live':
        return False
    from sqlalchemy.orm import object_session
    db = object_session(o)
    if db is None:
        return False
    return _user_exit_fills(book, o, legs) > _absorbed(db, o, book, legs)


def _cap_zero_twice(o: Order, cap, want) -> bool:
    """True once FYERS has listed nothing left for this row's legs on two passes in a row (like the flat guard)."""
    if cap is None or want > 0:
        _CAP_ZERO.pop(o.id, None)
        return False
    _CAP_ZERO[o.id] = _CAP_ZERO.get(o.id, 0) + 1
    return _CAP_ZERO[o.id] >= 2


def _user_cover(o: Order, book: dict, legs: set, get_net=None):
    """(stop, target, cap) for one book. stop/target = shares already covered by the USER's own working exit orders for
    this row's stock: untagged, intraday, opposite side, not any platform row's leg, each no bigger than the row holds
    (a bigger one is the user's entry, e.g. a reversal). Stop-type orders count only under the 'stop' rule; a LIMIT
    exit priced through the market is a triggered stop and counts as stop cover. cap = what FYERS holds for this row
    when the user has exit orders working or filled in this stock (their fills are not booked on the row yet): the
    platform's legs never cover more than is held. (0, 0, None) with one-book off."""
    if not _row_book(o) or o.mode != 'live':
        return 0, 0, None
    rem = _remaining(o)
    sym = watchpins.bare(o.symbol)
    mine = set(legs) | {o.stop_order_id, o.target_order_id} | set(_OWN_CANCELS)
    stops, targets = _user_protective_orders(book, sym, o.side, mine)
    exit_side = -1 if o.side == 'LONG' else 1
    filled = any(bid not in mine and not _app_tagged(v.get('tag')) and int(v.get('filled_qty') or 0)
                 and watchpins.bare(str(v.get('symbol') or '')) == sym and int(v.get('side') or 0) == exit_side
                 and str(v.get('product') or 'INTRADAY').upper() in ('INTRADAY', 'CO', 'BO')
                 for bid, v in book.items())
    if not (stops or targets or filled):
        return 0, 0, None
    positions = get_net() if get_net else None
    prow = (positions or {}).get(sym) if positions is not None else None
    ltp = (prow or {}).get('last_price')

    def unfilled(v):
        return int(v.get('qty') or 0) - int(v.get('filled_qty') or 0)
    rule_stop = _opposite_stop_rule(o) == 'stop'
    cs = ct = 0
    for _, v in stops:
        if rule_stop and unfilled(v) <= rem:
            cs += unfilled(v)
    for _, v in targets:
        if unfilled(v) > rem:
            continue
        if _stop_side_marketable(o.side, v.get('limit_price'), ltp) and ltp:
            cs += unfilled(v)                          # a triggered stop-limit (shown as a limit through the price)
        else:
            ct += unfilled(v)
    if cs > rem:
        _COVER_ALERTS.add((o.id, 'stops'))
    cap = None
    if prow is not None and (_age(o.filled_at) > _POSITION_LAG_SECONDS or _fill_driven(o, book, legs)):
        from sqlalchemy.orm import object_session
        db = object_session(o)
        nq_ = int(prow.get('net_qty') or 0)
        alloc = _stock_alloc(db, o, max(0, nq_) if o.side == 'LONG' else max(0, -nq_), book) if db is not None else None
        cap = None if alloc is None else _remaining(o) - alloc   # its own part after the stock's shortfall
    return min(cs, rem), min(ct, rem), cap


def fetch_orderbook_after(app_id, token) -> dict:
    """A fresh order-book read (used after a positions read, to rule out a fill that landed in between)."""
    from .broker_orders import fetch_orderbook
    return fetch_orderbook(app_id, token)


_PRICE_SEEN: dict = {}        # (broker order id, field) -> broker value seen on the previous pass


def _user_held(db: Session, o: Order, positions) -> int | None:
    """Shares FYERS holds in this row's direction that are not another open platform row's (None: unknown)."""
    if positions is None:
        return None
    sym = watchpins.bare(o.symbol)
    if sym not in (positions or {}):
        # FYERS lists every stock traded today, flat ones at net 0; a stock MISSING from an ok reply is a glitch
        # (an empty reply), not "holds nothing".
        return None
    net = int((positions[sym] or {}).get('net_qty') or 0)
    held = max(0, net) if o.side == 'LONG' else max(0, -net)
    others = sum(_remaining(x) for x in db.query(Order).filter(
        Order.user_id == o.user_id, Order.mode == 'live', Order.status == 'open', Order.side == o.side,
        Order.id != o.id).all() if watchpins.bare(x.symbol) == sym)
    return max(0, held - others)


def _leg_size(o: Order, kind: str, bid, row: dict | None, app_want: int, get_net, settled: bool = False,
              cover: int = 0):
    """How many shares this protective leg should cover, and whether to leave it alone this pass: the row's own
    (app_want), except - one book - a size the USER raised to cover shares they added in FYERS, which is kept while
    that addition is merged into the row (see below).
    Returns (qty, wait): wait=True means "don't touch it this pass"."""
    from .broker_orders import OWN_LEG_QTY
    _q = int((row or {}).get('qty') or 0)
    if not (settled and row and row.get('status') == 'pending' and _row_book(o) and _q > app_want
            and not int(row.get('filled_qty') or 0)):
        return app_want, False
    db = None
    try:
        from sqlalchemy.orm import object_session
        db = object_session(o)
    except Exception:
        db = None
    held = _user_held(db, o, get_net()) if db is not None else None
    if str(bid) not in OWN_LEG_QTY and str(bid) not in _HELD_RAISE:
        # A size never seen by this process (e.g. after a restart) is OURS - unless FYERS holds more than the row
        # (shares added in FYERS, being merged), the one case a user's raise is expected. With the holding unknown
        # (the positions read failed) nothing is decided: the leg is left as it is this pass.
        if held is None:
            # Left alone only briefly, and never when the user's own exit orders already cover part of it (together
            # they could cover more than is held): after ~30 s without a positions read it is sized to the row.
            n = _UNKNOWN_HOLD[str(bid)] = _UNKNOWN_HOLD.get(str(bid), 0) + 1
            if not cover and n <= _UNKNOWN_HOLD_PASSES:
                return _q, True
            OWN_LEG_QTY[str(bid)] = _q                 # decided: from now on it is the row's own and follows app_want
            if n > _UNKNOWN_HOLD_PASSES and db is not None:
                usr = db.get(User, o.user_id)
                if usr is not None:
                    _alert(db, usr, o, 'leg_size_unconfirmed', f'{watchpins.bare(o.symbol)}: the {kind} order\'s size '
                           f'({_q}) could not be confirmed against FYERS (positions unreadable), so it is set to this '
                           f'position\'s own {app_want} shares. Check the FYERS app if you added shares there.')
            return app_want, False
        _UNKNOWN_HOLD.pop(str(bid), None)
        if held <= _remaining(o):
            OWN_LEG_QTY[str(bid)] = _q
    _ours = OWN_LEG_QTY.get(str(bid))
    if _q == _HELD_RAISE.get(str(bid)) or (_q != _ours and _q != _remaining(o)):
        # (only a size the USER set: ours - as placed/last modified, or the row's full size - follows app_want)
        # One book: a leg the user raised to cover shares they added in FYERS is kept while that addition is being
        # merged into the row - never shrunk back and re-raised. Hard rule: together with the user's own exit orders
        # on that side it never covers more than FYERS holds.
        limit = held - int(cover or 0) if held is not None else None
        if limit is not None and _q <= limit:
            return _q, True
        if limit is not None and limit > app_want:
            # Raised beyond what was added (e.g. 50 bought, leg raised to 60): cut to what FYERS holds (less the
            # user's own cover), not back to the app's own part - and remember that size as the user's.
            _HELD_RAISE[str(bid)] = limit
            return limit, False
    return app_want, False



_FLAT_SEEN: dict = {}         # order id -> 1 when the previous pass already saw the stock flat (legs part-filled)
_TARGET_BEFORE_OWN_MODIFY: dict = {}   # target leg id -> its price before an own modify whose outcome is unknown


def _adopt_broker_prices(o: Order, book: dict) -> int:
    """The user changed the stop trigger or the target price of an app position in the FYERS app: adopt it into the
    row (o.stop / o.target), note it once, and lock the target so the dynamic target never overrides the user.
    A difference must be seen on TWO consecutive passes with the same broker value, and never within a minute of
    the app's own modify: an order book read taken a moment before the app moved a price (the user's edit in the
    app, or the dynamic target) would otherwise look like a change made in FYERS and undo it. Returns 1 if changed."""
    from .broker_orders import _tick, modified_by_us_recently
    sym = _fy_symbol(o.symbol)
    changed = 0
    for attr, field, types in (('stop_order_id', 'stop_price', (3, 4)), ('target_order_id', 'limit_price', (1,))):
        bid = getattr(o, attr)
        row = book.get(bid) if bid else None
        key = (str(bid), field)
        if not row or row.get('status') != 'pending' or row.get('type') not in types or not row.get(field):
            _PRICE_SEEN.pop(key, None)
            continue
        try:
            broker = float(row[field])
        except (TypeError, ValueError):
            continue
        mine = o.stop if attr == 'stop_order_id' else o.target
        before = _TARGET_BEFORE_OWN_MODIFY.get(str(bid)) if attr == 'target_order_id' else None
        if before is not None and abs(broker - _tick(before, sym)) < 1e-6:
            _TARGET_BEFORE_OWN_MODIFY.pop(str(bid), None)
            o.target = broker                          # our own re-aim did not take: back to the broker's, unlocked
            changed = 1
            continue
        same = mine is not None and abs(broker - _tick(float(mine), sym)) < 1e-6
        if same and before is not None:
            _TARGET_BEFORE_OWN_MODIFY.pop(str(bid), None)   # our re-aim did take
        if same or modified_by_us_recently(bid):
            _PRICE_SEEN.pop(key, None)
            continue
        if _PRICE_SEEN.get(key) != broker:
            _PRICE_SEEN[key] = broker                  # first sighting: confirm on the next pass
            continue
        _PRICE_SEEN.pop(key, None)
        if attr == 'stop_order_id':
            o.stop = broker
            _note_once(o, 'STOP CHANGED IN FYERS', f' to {broker:g}')
        else:
            o.target = broker
            o.target_locked = 1                        # the user's price: the dynamic target must not move it
            _note_once(o, 'TARGET CHANGED IN FYERS', f' to {broker:g}')
        changed = 1
    return changed


def _adopt_entry_edit(o: Order, info: dict) -> int:
    """The user changed the quantity or limit price of a WORKING entry order in the FYERS app: the row follows, so the
    app shows what will really be bought (owner 2026-12-21: 100 raised to 200 in FYERS still showed 100). As for the
    protective legs, a difference counts only when two consecutive passes read the same broker value - one book read
    taken just before an edit made in our own app must not undo it. Returns 1 if changed."""
    from .broker_orders import _tick
    bid = str(o.broker_order_id)
    changed = 0
    if info.get('status') != 'pending':
        for f in ('entry_qty', 'entry_price'):
            _PRICE_SEEN.pop((bid, f), None)
        return 0
    try:
        qty = int(info.get('qty') or 0)
        price = float(info.get('limit_price') or 0) if info.get('type') == 1 else 0.0
    except (TypeError, ValueError):
        return 0
    limit = (o.order_type or 'limit') == 'limit'
    for field, broker, same in (
            ('entry_qty', qty, qty == int(o.qty or 0)),
            ('entry_price', price, o.entry is not None and abs(price - _tick(float(o.entry), _fy_symbol(o.symbol))) < 1e-6)):
        key = (bid, field)
        if broker <= 0 or same or (field == 'entry_price' and not limit):
            _PRICE_SEEN.pop(key, None)
            continue
        if _PRICE_SEEN.get(key) != broker:
            _PRICE_SEEN[key] = broker                  # first sighting: confirm on the next pass
            continue
        _PRICE_SEEN.pop(key, None)
        if field == 'entry_qty':
            if o.margin_used and o.qty:
                o.margin_used = round(o.margin_used * broker / o.qty, 2)
            _note_once(o, 'QTY CHANGED IN FYERS', f' {o.qty} to {broker}')
            o.qty = broker
        else:
            _note_once(o, 'ENTRY CHANGED IN FYERS', f' to {broker:g}')
            o.entry = broker
        changed = 1
    return changed


def _raised_cover_not_reversed(o: Order, book: dict, per: dict, get_net) -> bool:
    """One book: an exit leg filled more than this row held because the USER had raised its quantity (its size is
    not one the app placed or set), and FYERS shows no reversed position - so the extra closed the user's own shares.
    Unknown holding / app-sized leg / reversed account -> False (the overfill alert stands)."""
    if not _row_book(o) or o.mode != 'live':
        return False
    from .broker_orders import OWN_LEG_QTY
    raised = False
    for attr in ('stop_order_id', 'target_order_id'):
        bid = getattr(o, attr, None)
        row = book.get(bid) if bid and per.get(attr) else None
        # A size this process never recorded (e.g. after a restart) counts as OURS: the overfill alert then stands -
        # the safe direction.
        if row and int(row.get('filled_qty') or 0) and str(bid) in OWN_LEG_QTY \
                and int(row.get('qty') or 0) != OWN_LEG_QTY.get(str(bid)) and int(row.get('qty') or 0) != int(o.qty or 0):
            raised = True
    if not raised:
        return False
    return _not_reversed(o, get_net())


def _not_reversed(o: Order, positions) -> bool:
    """FYERS lists this stock and the account is flat or still on the row's side (False when unknown)."""
    if positions is None:
        return False
    sym = watchpins.bare(o.symbol)
    if sym not in positions:
        return False
    net = int((positions[sym] or {}).get('net_qty') or 0)
    return net >= 0 if o.side == 'LONG' else net <= 0


def _added_shares_fills(db: Session, user: User, app_id, token, o: Order, book: dict, extra: int, fq: int):
    """One book, at the close of a row whose raised leg also closed `extra` shares the user had added in FYERS before
    the merge confirmed them (see `_sync_book_positions`: two positions sightings): [(qty, price)] of the user's own
    entry fills that ARE those shares - or None when today's order book does not prove it, and the caller keeps the
    "[also closed N of your own shares]" close. Nothing is guessed; the proof is the stock's whole intraday book:
      * the row is a plain app row: not adopted, nothing merged before, its own entry order (tag rr<id>) filled
        exactly its quantity, and it has a fill price;
      * it is this user's only open row in the stock, and no other login's order filled in it;
      * the user's own (untagged) intraday ENTRY-side fills in the stock add up to exactly `extra`;
      * every exit-side fill - this row's own orders (rr<id>s/t/x..) and the user's untagged ones - is on this row
        (already booked, or the `fq` being booked now), so none of the user's sales is unaccounted for;
      * the stock's intraday book nets to zero (every order, any tag): nothing left over, nothing reversed.
    Each fill's price is the trade book's true average when it has exactly that order's fills (one read, only here),
    else the order book's traded price; an order with neither -> None."""
    if o.mode != 'live' or getattr(o, 'sim', 0) or o.source == 'fyers' or getattr(o, 'fyers_merged', 0):
        return None
    if extra <= 0 or o.fill_price is None or not o.broker_order_id:
        return None
    sym = watchpins.bare(o.symbol)
    entry_side = 1 if o.side == 'LONG' else -1
    tag0 = f'rr{o.id}'
    attached = {o.stop_order_id, o.target_order_id, o.exit_order_id} - {None}
    if any(x.id != o.id and watchpins.bare(x.symbol) == sym for x in db.query(Order).filter(
            Order.user_id == o.user_id, Order.mode == 'live', Order.status.in_(('open', 'pending'))).all()):
        return None                                    # another row of theirs in this stock: whose shares is unclear
    if _another_users_trade(db, user, sym, book):
        return None
    own_entry = own_exit = user_exit = net = 0
    adds = []
    for bid, v in (book or {}).items():
        if watchpins.bare(str(v.get('symbol') or '')) != sym:
            continue
        if str(v.get('product') or 'INTRADAY').upper() not in ('INTRADAY', 'CO', 'BO'):
            continue
        f = int(v.get('filled_qty') or 0)
        side = int(v.get('side') or 0)
        if not f:
            continue
        if side not in (1, -1):
            return None
        net += f * side
        tag = str(v.get('tag') or '')
        mine = bid == o.broker_order_id or bid in attached or tag in (tag0, tag0 + 's', tag0 + 't') \
            or tag.startswith(tag0 + 'x')
        if mine:
            if side == entry_side:
                own_entry += f
            else:
                own_exit += f
        elif not _app_tagged(tag):
            if side == entry_side:
                adds.append((bid, f, v.get('traded_price')))
            else:
                user_exit += f
    if net != 0 or own_entry != int(o.qty or 0) or sum(f for _, f, _ in adds) != int(extra):
        return None
    if own_exit + user_exit != int(o.booked_qty or 0) + int(fq):
        return None
    try:
        from .broker_orders import fetch_trade_averages, OrderError
        try:
            true = fetch_trade_averages(app_id, token)
        except OrderError:
            true = {}
        out = []
        for bid, f, px in adds:
            if bid in true and int(true[bid][0]) == f:
                px = true[bid][1]
            px = float(px or 0)
            if not px > 0:
                return None                            # FYERS gave no price for it
            out.append((f, px))
        return out
    except (TypeError, ValueError):
        return None


def _absorb_added_at_close(db: Session, o: Order, fills: list, book: dict) -> int:
    """The row takes in the shares of `_added_shares_fills` just before it is closed - as `_merge_into_row` would have:
    its quantity grows, its fill price becomes the quantity-weighted average of its own fill and theirs (what FYERS
    shows for the position), fyers_merged=1. A part booked earlier is re-based to that average, so the closed row's
    total equals FYERS's realised P&L for the stock. margin_used is left as it is. Returns the shares added."""
    n = sum(int(q) for q, _ in fills)
    q0, p0 = int(o.qty or 0), float(o.fill_price)
    avg = (p0 * q0 + sum(int(q) * float(px) for q, px in fills)) / (q0 + n)
    booked = int(o.booked_qty or 0)
    absorbed = _user_exit_fills(book, o, _open_legs(db, o.user_id))   # as _merge_into_row (read before any change)
    if booked:
        o.booked_pnl = round(float(o.booked_pnl or 0.0) + (p0 - avg) * booked * (1 if o.side == 'LONG' else -1), 2)
    o.qty = q0 + n
    o.fill_price = avg
    o.user_fills_absorbed = absorbed
    o.fyers_merged = 1
    _set_flag(o, 'F')                                  # priced from the user's own fills
    decision_log.fyers_merge(db, o, n, avg, q0, book, at_close=True, fills=fills)   # pure recording; never raises
    return n


def _own_shares_closed(o: Order) -> int:
    """Shares of the user's own that this row's raised leg closed, as recorded in its note at the close."""
    import re
    m = re.search(r'\[also closed (\d+) of your own shares\]', o.note or '')
    return int(m.group(1)) if m else 0


_HAND_STOP_ROWS: set = set()    # app rows (two-way sync off) whose stop the user cancelled by hand in FYERS


def _hand_stop_room(o: Order, book: dict, get_net, legs: set):
    """For an app row whose stop the user cancelled by hand: the most our re-placed stop may cover - what FYERS holds in
    the row's direction less the user's own working stop orders in the stock (untagged, exit side, stop types, not any
    row's leg) - so the working sell (buy) stops never exceed what is held. None = not known (no positions read)."""
    positions = get_net()
    sym = watchpins.bare(o.symbol)
    net = (positions or {}).get(sym) if positions is not None else None
    if net is None:
        return None
    held = int(net.get('net_qty') or 0) * (1 if o.side == 'LONG' else -1)
    exit_side = -1 if o.side == 'LONG' else 1
    mine = set(legs) | {o.stop_order_id, o.target_order_id}
    theirs = sum(max(0, int(v.get('qty') or 0) - int(v.get('filled_qty') or 0)) for bid, v in (book or {}).items()
                 if bid not in mine and v.get('status') == 'pending' and not _app_tagged(v.get('tag'))
                 and int(v.get('side') or 0) == exit_side and int(v.get('type') or 0) in (3, 4)
                 and str(v.get('product') or 'INTRADAY').upper() == 'INTRADAY'
                 and watchpins.bare(str(v.get('symbol') or '')) == sym)
    return max(0, held - theirs)


def _socket_oco_hold(o: Order, book: dict, get_net=None) -> bool:
    """True while one of this row's legs was cancelled by the ORDER SOCKET because its partner leg reported FILLED, and
    the order book does not show that fill yet (it lags the push). The row is then left exactly as it is: re-placing the
    cancelled leg would put a new exit order on an account that is already flat (review R1b). Held at most
    _SOCKET_OCO_HOLD_SECONDS; after that, a partner the book still shows working means the push was wrong and the
    normal pass re-places the cancelled leg."""
    legs = (o.stop_order_id, o.target_order_id)
    for sib in legs:
        rec = _SOCKET_OCO.get(sib) if sib else None
        if not rec:
            continue
        partner, at = rec
        if partner not in legs or (book.get(partner) or {}).get('status') == 'filled' \
                or _mono() - at > _SOCKET_OCO_HOLD_SECONDS:
            _SOCKET_OCO.pop(sib, None)                 # shown filled (the pass books it) / expired: normal handling
            continue
        if sib == o.stop_order_id and get_net is not None:
            # The STOP was the one cancelled (the socket said the target filled): the row must not sit without a stop.
            # FYERS still holding the whole position = the push was wrong - the stop is put back at once.
            positions = get_net()
            net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
            held = int((net or {}).get('net_qty') or 0) * (1 if o.side == 'LONG' else -1)
            if net is not None and held >= _remaining(o):
                _SOCKET_OCO.pop(sib, None)
                continue
        return True
    return False


def _flat_for_row(o: Order, book: dict, get_net) -> bool:
    """A successful positions read shows this row's stock FLAT (listed at 0, or not listed although not traded today)."""
    positions = get_net()
    if positions is None:
        return False
    net = positions.get(watchpins.bare(o.symbol))
    return (net is not None or not _traded_today(o, book)) and int((net or {}).get('net_qty') or 0) == 0


def _flat_wait_pass(db: Session, user: User, app_id, token, o: Order, book: dict, get_net, cancel):
    """A row FYERS showed flat whose close is waiting for the fills that explain it (its legs were cancelled then).
    Returns the pass's result, or None to continue the normal pass:
      * one of its legs is shown FILLED: None - the normal pass books it (a fill is unaffected by our cancel);
      * still flat: closed at the price the fills prove, else - once _FLAT_WAIT_SECONDS have passed - at the best
        price available, said approximate; meanwhile nothing is placed and the user is synced every pass;
      * holding again (the flat reply was wrong): None - the normal pass puts its legs back.
    A positions read that fails decides nothing (0)."""
    from .broker_orders import OrderError
    if any((book.get(x) or {}).get('status') == 'filled' for x in (o.stop_order_id, o.target_order_id) if x):
        _FLAT_WAITS.pop(o.id, None)
        return None
    positions = get_net()
    if positions is None:
        _BOOK_URGENT.add(user.id)
        return 0
    net = positions.get(watchpins.bare(o.symbol))
    if not ((net is not None or not _traded_today(o, book)) and int((net or {}).get('net_qty') or 0) == 0):
        _FLAT_WAITS.pop(o.id, None)
        return None
    for x in (o.stop_order_id, o.target_order_id):
        cancel(x)                                      # (again, if one is still shown working)

    def newer():
        try:
            return fetch_orderbook_after(app_id, token)
        except OrderError:
            return None
    want = _remaining(o)
    px = _exit_px_from_fills(db, o, book, want)
    fresh = None
    if px is None:
        fresh = newer()
        if fresh is not None:
            px = _exit_px_from_fills(db, o, fresh, want)
    if px is None and _mono() - _FLAT_WAITS.get(o.id, _mono()) < _FLAT_WAIT_SECONDS:
        _BOOK_URGENT.add(user.id)
        return 0
    _FLAT_WAITS.pop(o.id, None)
    px, quality = _flat_exit_price(db, o, net, fresh if fresh is not None else book)
    mark_closed(o, px, note='Closed at broker (position flat).' + _flat_note(quality))
    if quality == 'unknown':
        _alert(db, user, o, 'price_unknown', f'{watchpins.bare(o.symbol)}: this position was closed '
               f'outside the app and its exit price could not be read. Its P&L in the app is not real.')
    return 1


def _sync_open(db: Session, user: User, app_id, token, o: Order, book: dict, get_net) -> int:
    """Reconcile ONE open live position against the order book: settle an exit in flight, close it when the
    broker's fills cover the position, and keep exactly one correctly-sized stop (and target) working."""
    from .broker_orders import cancel_live_order, modify_live_order, modify_stop_leg, LegNotAStop, OrderError

    def cancel(bid):
        # Best effort here; a leg that survives is cancelled again by the closed-row sweep in _sync_live.
        if bid and bid not in (_EXIT_WANTED, _EXIT_UNCONFIRMED) and (book.get(bid) or {}).get('status') == 'pending':
            try:
                cancel_live_order(app_id, token, bid)
                _OWN_CANCELS.add(bid)
            except OrderError:
                pass

    if not o.exit_order_id and _socket_oco_hold(o, book, get_net):
        return 0                                       # a leg filled per the socket; the book has not caught up yet
    if o.id not in _FLAT_WAITS and not o.exit_order_id and 'FLAT AT BROKER' in (o.note or '') \
            and not any((book.get(x) or {}).get('status') == 'pending' for x in (o.stop_order_id, o.target_order_id) if x) \
            and _flat_for_row(o, book, get_net):
        _FLAT_WAITS[o.id] = _mono()                    # a wait lost in an engine restart: rebuilt, legs never re-placed
    if o.id in _FLAT_WAITS and not o.exit_order_id:
        done = _flat_wait_pass(db, user, app_id, token, o, book, get_net, cancel)
        if done is not None:
            return done
    if o.exit_order_id == _EXIT_WANTED:               # exit decided, legs being cancelled: push it on
        _drive_exit(db, user, app_id, token, o, book)
        return 1
    if o.exit_order_id == _EXIT_UNCONFIRMED:          # exit sent, reply lost: look for it by its tag
        found = next((bid for bid, v in book.items() if v.get('tag') == _exit_tag(o)
                      and v.get('status') in ('pending', 'filled')), None)
        refused = any(v.get('tag') == _exit_tag(o) and v.get('status') in ('rejected', 'cancelled')
                      for v in book.values())      # THIS attempt was rejected (each attempt has its own tag)
        if found:
            o.exit_order_id = found
        elif refused or _age(o.exit_sent_at) > _UNCONFIRMED_GRACE_SECONDS:
            # It was rejected, or never reached the broker. Back to WANTED: the drive re-checks the legs and
            # the broker's net position before anything is sent again.
            if refused:
                _exit_resolved(o)              # that attempt is finished; if it merely timed out it stays the
            o.exit_order_id = _EXIT_WANTED     # in-flight attempt, so the drive can still adopt it if it lands
            o.exit_sent_at = datetime.utcnow()
            _note_once(o, 'EXIT NOT AT BROKER, retrying')
            return 1
        else:
            return 0
    fq, avg, per = _leg_fills(o, book)
    rem = _remaining(o)
    short = int(_PART_CLOSE_SEEN.get(o.id) or 0)

    def book_manual_short(n):
        """Book `n` shares the user closed by hand (approximate price: FYERS's sell average here blends in our
        own leg fill)."""
        positions = get_net()
        net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
        px = (net or {}).get('last_price') or o.fill_price or o.entry
        ref = o.fill_price if o.fill_price is not None else o.entry
        try:
            o.booked_pnl = float(o.booked_pnl or 0) + (float(px) - float(ref)) * n * (1 if o.side == 'LONG' else -1)
        except (TypeError, ValueError):
            pass
        o.booked_qty = int(o.booked_qty or 0) + n
        _set_flag(o, 'X')                              # booked at an approximate price
        _absorb_user_sale(db, o, book, n)              # the user's sale is now reflected in the row
        _note_once(o, 'PART CLOSED IN FYERS', f': {n} sh')
        _note_once(o, 'PART CLOSE PRICE', ': exit price approximate: last traded price')

    if short and fq:
        if fq >= rem - short:
            # The legs were shrunk to what FYERS held after a manual part-close (first sighting) and one of them
            # has now filled the rest: the manual part is booked now so the close and the OCO below see the true
            # size (else the sibling leg would stay working on a flat account) - but only when FYERS confirms it
            # (holds exactly rem - fq - short). Our own legs filling the whole row (fq >= rem) mean the shortfall
            # was ours (e.g. a leg the book listed late): never booked, the sighting is dropped.
            _PART_CLOSE_SEEN.pop(o.id, None)
            if fq < rem:
                positions = get_net()
                net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
                if net is not None and abs(int(net.get('net_qty') or 0)) == rem - fq - short:
                    book_manual_short(short)
                    rem = _remaining(o)
        else:
            # Our own leg has part-filled while a manual shortfall is being confirmed. Which explains the shortfall
            # is decided by what FYERS holds now:
            #   held == rem - fq - short  -> the manual part-close is real: keep it (the resize below keeps the legs
            #                                at what is held);
            #   held == rem - fq          -> OUR fill was the shortfall (e.g. positions saw a stop fill before the
            #                                order book): drop it, and cancel a leg left covering less than is held.
            #                                It is NOT booked here: the next pass books it from the book as it then
            #                                stands, so fills landing before the cancel takes effect are counted.
            #   unknown / anything else   -> wait.
            positions = get_net()
            net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
            if net is not None:
                held = abs(int(net.get('net_qty') or 0))
                if held == rem - fq - short and held != rem - fq:
                    # FYERS holds exactly what a real manual part-close plus our own fills leave: book it now (the
                    # second sighting, with our fills accounted for); the legs are already sized to what is held.
                    _PART_CLOSE_SEEN.pop(o.id, None)
                    book_manual_short(short)
                    return 1
                if held == rem - fq and held != rem - fq - short:
                    _PART_CLOSE_SEEN.pop(o.id, None)
                    stop_i = book.get(o.stop_order_id) if o.stop_order_id else None
                    if stop_i and stop_i.get('status') == 'pending' and \
                            int(stop_i.get('qty') or 0) - int(stop_i.get('filled_qty') or 0) < held:
                        cancel(o.stop_order_id)          # -> booked and re-placed at the held size next pass
                    return 1
    if rem > 0 and fq >= rem:
        if per['exit_order_id']:
            reason = o.exit_reason or 'manual'
            note = _EXIT_NOTES.get(reason, 'Closed at broker.')
        elif per['stop_order_id']:
            reason, note = 'stop', 'Stopped out (protective stop leg).'
        else:
            reason, note = 'target', 'Target hit (protective target leg).'
        _proof: dict = {}

        def _proven_adds(per_) -> bool:
            """A stop/target leg (never a market exit of ours) filled more than the row held, and today's order book
            alone proves the extra was exactly shares the user added in FYERS (`_added_shares_fills`)."""
            if not _row_book(o) or per_['exit_order_id'] or not (per_['stop_order_id'] or per_['target_order_id']):
                return False
            try:
                _proof['adds'] = _added_shares_fills(db, user, app_id, token, o, book, fq - rem, fq)
            except Exception as e:
                print(f'[order-engine] added-shares check skipped for order {o.id}: {type(e).__name__}: {e}')
                _proof['adds'] = None
            return bool(_proof['adds'])

        _extra = 0
        try:
            import re as _re
            _m = _re.findall(r'CLOSE-ALL EXTRA (\d+)', o.note or '')
            _extra = int(_m[-1]) if _m else 0
        except ValueError:
            _extra = 0
        if fq > rem and per['exit_order_id'] and _extra and fq <= rem + _extra:
            note += f' [also closed {fq - rem} of your own shares]'   # sold on purpose: the stock's last row at a close-all
        elif fq > rem and (_raised_cover_not_reversed(o, book, per, get_net) or _proven_adds(per)):
            # The user's raised leg also closed shares they had added in FYERS before the merge confirmed them. When
            # the order book proves which fills those were, the row takes them in first - it closes exactly as if
            # the merge had already happened (the whole quantity, FYERS's average, FYERS's P&L); otherwise as before.
            # (After an engine restart the leg's own size is not remembered, so "the user raised it" cannot be said -
            # but the order book's proof needs no memory: when it holds, the same close applies; when it does not,
            # the overfill alert below stands.)
            _adds = _proof.get('adds')
            if 'adds' not in _proof:
                try:
                    _adds = _added_shares_fills(db, user, app_id, token, o, book, fq - rem, fq)
                except Exception as e:                  # never a reason not to close the row
                    print(f'[order-engine] added-shares check skipped for order {o.id}: {type(e).__name__}: {e}')
                    _adds = None
            _n = 0
            if _adds:
                try:                                    # its one read comes before any change to the row
                    _n = _absorb_added_at_close(db, o, _adds, book)
                except Exception as e:
                    print(f'[order-engine] added shares not absorbed for order {o.id}: {type(e).__name__}: {e}')
                    _n = 0
            if _n:
                note += f' [includes {_n} shares you added in FYERS]'
                _alert(db, user, o, 'book_absorbed_at_close', f'{watchpins.bare(o.symbol)}: your FYERS order (whose '
                       f'quantity you had raised) closed the whole position; this trade now includes the {_n} shares '
                       f'you added in FYERS ({rem} -> {_remaining(o)} shares, average entry {float(o.fill_price):.2f}).')
            else:
                note += f' [also closed {fq - rem} of your own shares]'
                _alert(db, user, o, 'user_cover', f'{watchpins.bare(o.symbol)}: your FYERS order (whose quantity you '
                       f'had raised) also closed {fq - rem} of your own shares; the app booked only its {rem}.')
        elif fq > rem:
            note += f' [OVERFILL {fq}/{rem}]'
            _alert(db, user, o, 'overfill', f'{watchpins.bare(o.symbol)}: exit orders filled {fq} shares against a '
                   f'position of {rem}. A reverse position may be open. Check the FYERS app now.')
        for attr in ('stop_order_id', 'target_order_id', 'exit_order_id'):
            cancel(getattr(o, attr))
        mark_closed(o, avg, note=note, reason=reason)
        _STOP_LEG_REJECTS.pop(o.id, None); _STOP_PLACE_REFUSALS.pop(o.id, None)
        _STOP_REJECT_AT.pop(o.id, None); _STOP_WORKING_SINCE.pop(o.id, None); _HAND_STOP_ROWS.discard(o.id)
        return 1
    if o.exit_order_id:
        st = (book.get(o.exit_order_id) or {}).get('status')
        if st in ('rejected', 'cancelled'):
            why = o.exit_reason
            _drop_leg(o, 'exit_order_id', book); o.exit_reason = None
            _exit_resolved(o)
            _note_once(o, 'EXIT REJECTED BY BROKER')
            _alert(db, user, o, 'exit_rejected', f'{watchpins.bare(o.symbol)}: the exit order ({why}) was rejected '
                   f'by the broker. The position is still open; the stop is being put back.')
            return 1                                   # legs are re-placed on the next pass
        if st == 'filled':
            # The exit filled but for fewer shares than the row holds: the broker's position was smaller
            # (part was sold outside the app). Book what the exit did; the rest is decided by the broker's
            # actual position right now, not left "closing" forever.
            _drop_leg(o, 'exit_order_id', book); o.exit_sent_at = None
            _exit_resolved(o)                          # booked: its tag must never be adopted again
            positions = get_net()
            net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
            # (a stock traded today that is MISSING from the reply = an incomplete reply, not "flat": audit L-A4)
            if positions is not None and int((net or {}).get('net_qty') or 0) == 0 \
                    and (net is not None or not _traded_today(o, book)):
                for attr in ('stop_order_id', 'target_order_id'):
                    cancel(getattr(o, attr))
                _px, _q = _flat_exit_price(db, o, net, book)
                mark_closed(o, _px, note=_EXIT_NOTES.get(o.exit_reason or '', 'Closed at broker.') +
                            ' [broker held fewer shares than recorded]' + _flat_note(_q),
                            reason=o.exit_reason or 'manual')
                return 1
            o.exit_reason = None
            _note_once(o, 'EXIT FILLED FOR PART ONLY')
            return 1                                   # still holding some: legs are re-placed next pass
        if st is None and _age(o.exit_sent_at) > _UNCONFIRMED_GRACE_SECONDS:
            # Recorded as sent but the broker's book for today has no such order (e.g. a row carried over
            # from an earlier day). Stop waiting on it; the checks below decide what the position really is.
            o.exit_order_id = None; o.exit_reason = None
            _exit_resolved(o)
            _note_once(o, 'EXIT ORDER NOT IN BROKER BOOK')
            return 1
        return 0                                       # exit working: leave the position alone
    # ---- no exit in flight: keep the protective legs right ---------------------------------------------
    touched = 0
    hand_cancelled_now = False
    for kind, attr in (('stop', 'stop_order_id'), ('target', 'target_order_id')):
        bid = getattr(o, attr)
        _st = (book.get(bid) or {}).get('status') if bid else None
        if kind == 'stop' and _st == 'pending':
            # A stop WORKING: its rejections are history once it has kept working for 5 minutes (one accepted and
            # then rejected moments later must still count).
            since = _STOP_WORKING_SINCE.get(o.id)
            if not since or since[0] != bid:
                _STOP_WORKING_SINCE[o.id] = since = (bid, _mono())
            if _mono() - since[1] >= _STOP_WORKING_RESET_SECONDS:
                _STOP_LEG_REJECTS.pop(o.id, None); _STOP_REJECT_AT.pop(o.id, None)
        if bid and _st == 'cancelled' and bid not in _OWN_CANCELS and not o.exit_order_id \
                and _flat_for_row(o, book, get_net):
            # FYERS shows the stock FLAT: a cancelled leg is never put back (our own cancel whose record an engine
            # restart lost, or the user's): the close waits for the fills instead - no "cancelled at broker" alarm.
            _FLAT_WAITS.setdefault(o.id, _mono())
            _note_once(o, 'FLAT AT BROKER', ': legs cancelled, waiting for the fills to price the close')
            done = _flat_wait_pass(db, user, app_id, token, o, book, get_net, cancel)
            if done is not None:
                return max(done, 1)
        if bid and _st in ('rejected', 'cancelled'):
            ours = bid in _OWN_CANCELS                 # cancelled by our own exit attempt, not by the broker
            _OWN_CANCELS.discard(bid)
            _drop_leg(o, attr, book)                   # no longer working: re-place
            touched = 1
            if kind == 'stop' and not ours and _st == 'cancelled':
                # CANCELLED (the user in the FYERS app, or FYERS): put back, never counted towards a market exit - a
                # position must not be sold because its stop was cancelled by hand (audit L-A5).
                _note_once(o, 'STOP LEG CANCELLED AT BROKER')
                _HAND_STOP_ROWS.add(o.id); hand_cancelled_now = True
                _alert(db, user, o, 'stop_cancelled', f'{watchpins.bare(o.symbol)}: the stop order was cancelled at the '
                       f'broker (in the FYERS app?). Re-placing it - a position is never left without its stop.')
            elif kind == 'stop' and not ours:
                from types import SimpleNamespace
                now_m = _mono()
                _STOP_WORKING_SINCE.pop(o.id, None)
                times = [t for t in _STOP_REJECT_AT.get(o.id, []) if now_m - t < _STOP_REJECT_WINDOW_SECONDS] + [now_m]
                _STOP_REJECT_AT[o.id] = times
                n = _STOP_LEG_REJECTS[o.id] = len(times)
                _note_once(o, 'STOP LEG REJECTED BY BROKER')
                _alert(db, user, o, 'stop_rejected', f'{watchpins.bare(o.symbol)}: the stop order was rejected at the '
                       f'broker. Re-placing it.')
                book_row = o.source == 'fyers' or getattr(o, 'fyers_merged', 0)
                if n % _STOP_REJECT_ALERT_EVERY == 0:
                    if book_row:
                        # A FYERS-placed (or merged) position is never market-exited over its stop: retry, tell the user.
                        _alert(db, user, SimpleNamespace(id=f'{o.id}-rej{n}'), 'book_stop_refused',
                               f'{watchpins.bare(o.symbol)}: FYERS rejected this position\'s stop {n} times. It is NOT '
                               f'being closed; still retrying. Check it in the FYERS app NOW.')
                    elif n < _STOP_REJECTS_TO_EXIT:
                        _alert(db, user, SimpleNamespace(id=f'{o.id}-rej{n}'), 'stop_rejected_again',
                               f'{watchpins.bare(o.symbol)}: the stop order was rejected {n} times. Re-placing it; '
                               f'at {_STOP_REJECTS_TO_EXIT} within 30 minutes the position is exited at market.')
                if n >= _STOP_REJECTS_TO_EXIT and not book_row:
                    _alert(db, user, o, 'stop_fail', f'{watchpins.bare(o.symbol)}: the stop order was refused '
                           f'{n} times. Exiting the position at market.')
                    _exit_live(db, user, app_id, token, o, 'stop_fail')
                    return 1
    _, _, per = _leg_fills(o, book)
    rem = _remaining(o)
    if rem <= 0:
        return touched
    # One book: what the user's own working exit orders for this stock already cover is left to them (0, 0 when off).
    cover_s, cover_t, cap = _user_cover(o, book, _ROW_LEGS.get(o.user_id) or set(), get_net)
    base = rem - per['target_order_id'] - per['stop_order_id']
    if cap is not None:
        base = min(base, cap)                          # the user's own exit fills, not booked yet: never cover more
    if (o.id, 'stops') in _COVER_ALERTS:
        _alert(db, user, o, 'book_user_stops_exceed', f'{watchpins.bare(o.symbol)}: your own stop orders in FYERS for '
               f'this stock add up to more than the {rem} shares held. Together they could sell into a reverse '
               f'position - reduce them in the FYERS app.')
    if o.id in _HAND_STOP_ROWS and not _row_book(o):
        # The user cancelled our stop by hand (two-way sync off): it is put back, but only for what their own working
        # stop orders do not cover - read fresh right after the cancel (they may have placed one since this book).
        bk = book
        if hand_cancelled_now:
            try:
                bk = fetch_orderbook_after(app_id, token)
            except OrderError:
                bk = book
        room = _hand_stop_room(o, bk, get_net, _ROW_LEGS.get(o.user_id) or set())
        if room is not None:
            cover_s = max(cover_s, base - room)
    (_COVERED_BY_USER.add if (cover_s and base - cover_s <= 0) else _COVERED_BY_USER.discard)(o.id)
    if not o.stop_order_id or (o.target and not o.target_order_id):
        had_stop = bool(o.stop_order_id)
        if o.source == 'fyers' and not o.stop_order_id and o.stop and base - cover_s > 0:
            # A FYERS-placed position's stop must be placeable: one already through the last price is moved just
            # beyond it (never a market exit because of it).
            positions = get_net()
            lp = ((positions or {}).get(watchpins.bare(o.symbol)) or {}).get('last_price') if positions else None
            new, moved = _clamp_stop(o.symbol, o.side, o.stop, lp)
            if moved:
                o.stop = new
                _alert(db, user, o, 'book_stop_clamped', f'{watchpins.bare(o.symbol)}: the price had already passed '
                       f'this position\'s stop level, so its stop is set just beyond the last price ({new:g}).')
        if cover_s or cover_t:
            _place_protective_legs(app_id, token, o, book, qty=base - cover_s, qty_target=base - cover_t)
        else:
            _place_protective_legs(app_id, token, o, book, qty=base)
        db.commit()                                    # leg ids must survive a crash
        touched = 1
        n = _STOP_PLACE_REFUSALS.get(o.id, 0)
        if not o.stop_order_id and n and (o.source == 'fyers' or getattr(o, 'fyers_merged', 0)):
            # A FYERS-placed (or merged) position is never market-exited over a refused stop: retry (clamped) and
            # tell the user.
            if n >= _MAX_STOP_LEG_REJECTS:
                _alert(db, user, o, 'book_stop_refused', f'{watchpins.bare(o.symbol)}: FYERS refused this position\'s '
                       f'stop {n} times. It is NOT being closed; still retrying. Check it in the FYERS app.')
        elif not o.stop_order_id and n:
            # The broker REFUSED the stop outright (counted in _place_protective_legs; a lost reply or a
            # rate limit does not count). After a few refusals, holding a live position with no stop is the
            # worse risk: get out at market.
            if n >= _MAX_STOP_LEG_REJECTS:
                _alert(db, user, o, 'stop_fail', f'{watchpins.bare(o.symbol)}: the broker refused the stop '
                       f'order {n} times. Exiting the position at market.')
                _exit_live(db, user, app_id, token, o, 'stop_fail')
                return 1
        if not o.stop_order_id and not had_stop and _age(o.filled_at) > 20 and base - cover_s > 0:
            _alert(db, user, o, 'unprotected', f'{watchpins.bare(o.symbol)}: {o.side} {rem} shares has NO stop '
                   f'order at the broker (placing it keeps failing). Still retrying.')
    # A stop or target price changed by the user in the FYERS app is ADOPTED (never "corrected" back): the app's
    # records, risk, re-placement and resizing then use the user's price.
    touched |= _adopt_broker_prices(o, book)
    # A part-filled target shrinks the position: the stop must shrink with it or it would oversell.
    stop_i = book.get(o.stop_order_id) if o.stop_order_id else None
    # A manual part-close being confirmed (first sighting): the legs were already shrunk to what FYERS holds - keep
    # them there until it is booked (or turns out to be one of our own fills).
    short = int(_PART_CLOSE_SEEN.get(o.id) or 0)
    want = (min(rem - per['target_order_id'] - short, cap) if cap is not None
            else rem - per['target_order_id'] - short) - cover_s
    zero_twice = cover_s or _cap_zero_twice(o, cap, want)
    if zero_twice and want <= 0 and stop_i and stop_i.get('status') == 'pending' and stop_i.get('type') != 1 \
            and not per['stop_order_id']:
        # The user's own stop orders cover it all: one stop, theirs. Ours is only ASKED to go here; it stays on the row
        # until the order book shows it cancelled (the branch above then detaches it, booking any fill) - a cancel
        # that failed must not leave a working stop nobody tracks next to the user's (audit L-A3).
        cancel(o.stop_order_id)
        stop_i = None
        touched = 1
    settled = not any(per.values()) and not short          # no leg fill / part close in flight
    want, hold_stop = _leg_size(o, 'stop', o.stop_order_id, stop_i, want, get_net, settled, cover_s) if (stop_i and not
                                    per['stop_order_id']) else (want, False)
    if stop_i and not hold_stop and stop_i.get('status') == 'pending' and stop_i.get('qty') and want > 0 \
            and int(stop_i['qty']) != want and not per['stop_order_id']:
        if int(stop_i['qty']) < rem - per['target_order_id'] - short:
            _note_once(o, 'LEG QTY RESTORED', ': the stop covered fewer than the app holds; raised back')
        try:
            # The stop's ACTUAL type at the broker (FYERS turns our SL-M into an SL-Limit): same prices, new qty. A
            # stop-limit resize resends both prices, so read that order fresh first - a trigger the user moved in
            # FYERS a moment ago must not be undone by this pass's older book. (Residual window: a move made in the
            # few hundred ms between this read and the modify.)
            if stop_i.get('type') == 4:
                stop_i = fetch_orderbook_after(app_id, token).get(o.stop_order_id) or stop_i
            modify_stop_leg(app_id, token, o.stop_order_id, row=stop_i, qty=want, symbol=_fy_symbol(o.symbol))
            touched = 1
        except LegNotAStop:
            pass                                       # it has triggered: the fill sync books it
        except OrderError as e:
            _note_once(o, 'STOP RESIZE FAILED', f': {str(e)[:40]}')
    # ...and the target the same way: a target larger than what is held would oversell into a reverse position
    # with no stop (e.g. after part of it was closed by hand in FYERS).
    tgt_i = book.get(o.target_order_id) if o.target_order_id else None
    want_t = (min(rem - per['stop_order_id'] - short, cap) if cap is not None
              else rem - per['stop_order_id'] - short) - cover_t
    if (cover_t or (cap is not None and _CAP_ZERO.get(o.id, 0) >= 2)) and want_t <= 0 and tgt_i and tgt_i.get('status') == 'pending' and not per['target_order_id']:
        cancel(o.target_order_id)                      # (as the stop: detached only once the book shows it cancelled)
        tgt_i = None
        touched = 1
    want_t, hold_tgt = _leg_size(o, 'target', o.target_order_id, tgt_i, want_t, get_net, settled, cover_t) if (tgt_i and not
                                    per['target_order_id']) else (want_t, False)
    if tgt_i and not hold_tgt and tgt_i.get('status') == 'pending' and tgt_i.get('qty') and want_t > 0 and o.target \
            and int(tgt_i['qty']) != want_t and not per['target_order_id']:
        if int(tgt_i['qty']) < rem - per['stop_order_id'] - short:
            _note_once(o, 'LEG QTY RESTORED', ': the target covered fewer than the app holds; raised back')
        try:
            modify_live_order(app_id, token, o.target_order_id, order_type=1, qty=want_t,
                              limit_price=float(tgt_i.get('limit_price') or o.target), symbol=_fy_symbol(o.symbol))
            touched = 1
        except OrderError as e:
            _note_once(o, 'TARGET RESIZE FAILED', f': {str(e)[:40]}')
    if any(per.values()) and _age(o.filled_at) > _POSITION_LAG_SECONDS:
        # Some of our legs have filled but not the whole position, and FYERS shows the stock FLAT: the rest was
        # closed outside the app. Never leave a stop or target working on a flat account (it would open a new,
        # unprotected position): cancel them, book what they filled, close the remainder.
        positions = get_net()
        net = (positions or {}).get(watchpins.bare(o.symbol)) if positions is not None else None
        # (less an open cover / bracket order's shares: a separate position, never this row's. The order book and this
        # read are not the same moment, so nothing is done until a second pass in a row agrees.)
        nq_f = int((net or {}).get('net_qty') or 0) - _cover_order_net(book, watchpins.bare(o.symbol))
        flat_now = net is not None and nq_f == 0             # LISTED at 0 - an empty reply is not
        # The account is net the OTHER way (our leg and the user's own exit order together closed more than was held):
        # a stop left working here would add to that reversed position (review 2026-12-21).
        reversed_now = net is not None and bool(nq_f) and (nq_f > 0) != (o.side == 'LONG')
        if not (flat_now or reversed_now):
            _FLAT_SEEN.pop(o.id, None)
        elif not _FLAT_SEEN.get(o.id):
            _FLAT_SEEN[o.id] = 1                         # first flat read: cancel nothing until the next one agrees
        else:
            _FLAT_SEEN.pop(o.id, None)
            for attr in ('stop_order_id', 'target_order_id'):
                bid = getattr(o, attr)
                if bid:
                    cancel(bid)
                    _drop_leg(o, attr, book)
                    setattr(o, attr, bid)            # stays on the closed row: a cancel that failed is retried by its sweep
            px, quality = _flat_exit_price(db, o, net, book)
            if reversed_now:
                mark_closed(o, px, note=f'Closed at broker: exit orders filled more than was held (account now net {nq_f}).'
                            + _flat_note(quality), reason='manual')
                _alert(db, user, o, 'reversed', f'{watchpins.bare(o.symbol)}: exit orders together closed more than this '
                       f'{o.side} position held. FYERS now shows {nq_f:+d} shares - a position the other way. The old stop '
                       f'and target are being cancelled. Check it in the FYERS app now.')
                return 1
            mark_closed(o, px, note='Closed at broker (position flat) after a part fill of its exit orders.'
                        + _flat_note(quality), reason='manual')
            return 1
    if not any(per.values()) and (_age(o.filled_at) > _POSITION_LAG_SECONDS
                                  or _fill_driven(o, book, _ROW_LEGS.get(o.user_id) or set())):
        positions = get_net()                           # None = the read failed (unknown, do nothing)
        if positions is not None:
            # Closed outside the app (FYERS app, the broker's own intraday square-off) or a row left open
            # from an earlier day. A symbol missing from a successful read means the account holds none.
            net = positions.get(watchpins.bare(o.symbol))
            entry_today = _traded_today(o, book)        # (an adopted row has no entry id: any intraday fill counts)

            def _newer_book():
                try:
                    return fetch_orderbook_after(app_id, token)
                except OrderError:
                    return None
            if (net is not None or not entry_today) and int((net or {}).get('net_qty') or 0) == 0:
                # Priced BEFORE anything is cancelled: a leg of ours the book still shows working may well be what
                # filled (the book lags the positions reply) - then the row waits a pass for its real fill.
                px, quality = _flat_exit_price(db, o, net, book, fresh=_newer_book, may_wait=True)
                for attr in ('stop_order_id', 'target_order_id'):
                    cancel(getattr(o, attr))           # at once, always: never a working leg on a flat account
                if quality == 'wait':
                    # Only the CLOSE waits for the fills (a leg that already filled is unaffected by the cancel and
                    # is priced from the book on the next passes; see _flat_wait_pass). Synced every pass meanwhile.
                    _FLAT_WAITS.setdefault(o.id, _mono())
                    _BOOK_URGENT.add(user.id)
                    _note_once(o, 'FLAT AT BROKER', ': legs cancelled, waiting for the fills to price the close')
                    return 1
                mark_closed(o, px, note='Closed at broker (position flat).' + _flat_note(quality))
                if quality == 'unknown':
                    _alert(db, user, o, 'price_unknown', f'{watchpins.bare(o.symbol)}: this position was closed '
                           f'outside the app and its exit price could not be read. Its P&L in the app is not real.')
                return 1
            nq = int((net or {}).get('net_qty') or 0)
            if net is not None and nq and (nq > 0) != (o.side == 'LONG'):
                # A trade placed by hand in FYERS has more than offset this position: the account is now net the
                # other way. The app's stop/target would ADD to that opposite position if they triggered, so they
                # are cancelled and the app stops managing this trade (owner's rule: manual positions are the
                # user's). Booked at the last price; the user is told once.
                for attr in ('stop_order_id', 'target_order_id'):
                    cancel(getattr(o, attr))
                # The user's own exit fills when they are exactly this position's shares - else the last price, said so.
                px, quality = _flat_exit_price(db, o, net, book)
                mark_closed(o, px, note='Offset by a manual FYERS trade (account now net '
                            f'{nq}); the app no longer manages it.' + _flat_note(quality), reason='manual')
                _alert(db, user, o, 'offset_manual', f'{watchpins.bare(o.symbol)}: a manual trade in FYERS offset '
                       f'this {o.side} position - the account is now net {nq}. The app cancelled its stop and '
                       f'stopped managing it. Manage the remaining position in the FYERS app.')
                return 1
            alloc = _stock_alloc(db, o, abs(nq), book) if (net is not None and nq and (nq > 0) == (o.side == 'LONG')) else 0
            if alloc:
                # Part of it may have been closed by hand in FYERS. A stop/target fill that lands between this
                # pass's order-book read and the positions read looks exactly the same, so it is booked only when
                # certain: an order book read AFTER the positions read shows no fill on any of the stock's rows'
                # orders, and the same shortfall was seen on the previous pass as well. With several rows in the
                # stock the shortfall is the STOCK's (sum of remaining vs FYERS), allocated newest row first.
                gone = alloc
                srows = _stock_rows(db, o)
                try:
                    fresh = fetch_orderbook_after(app_id, token)
                except OrderError:
                    fresh = None
                # Only fills NEW since this pass started count (an old leg that part-filled and was cancelled was
                # booked by _drop_leg already and must not block this forever). A current leg that is part-filled
                # and unbooked never reaches here (the branch requires no fills on the row's legs).
                mine_filled = None if fresh is None else sum(
                    max(0, int(v.get('filled_qty') or 0) - int((book.get(bid) or {}).get('filled_qty') or 0))
                    for bid, v in fresh.items()
                    if any(bid in (x.stop_order_id, x.target_order_id)
                           or str(v.get('tag') or '').startswith((f'rr{x.id}s', f'rr{x.id}t', f'rr{x.id}x'))
                           for x in srows))
                # A lagging book: one of the stock's rows' own orders (a leg or exit just placed, or an exit still
                # unconfirmed) is not listed yet, so its fills can't be seen - the shortfall may be ours: unknown.
                if fresh is not None and any(
                        bid and (bid in (_EXIT_WANTED, _EXIT_UNCONFIRMED) or bid not in fresh)
                        for x in srows for bid in (x.stop_order_id, x.target_order_id, x.exit_order_id)):
                    mine_filled = None
                seen = _PART_CLOSE_SEEN.get(o.id)
                if mine_filled == 0 and seen == gone:
                    _PART_CLOSE_SEEN.pop(o.id, None)
                    # The user's own exit fills when they are exactly the shares gone - else the last price, said so.
                    px, _q = _flat_exit_price(db, o, net, fresh if fresh is not None else book, gone)
                    if _q != 'exact':
                        _note_once(o, 'PART CLOSE PRICE', ': ' + _flat_note(_q).strip(' []'))
                    ref = o.fill_price if o.fill_price is not None else o.entry
                    try:
                        o.booked_pnl = float(o.booked_pnl or 0) + (float(px) - float(ref)) * gone * (1 if o.side == 'LONG' else -1)
                    except (TypeError, ValueError):
                        pass
                    o.booked_qty = int(o.booked_qty or 0) + gone
                    for x in srows:                    # the user's sale is now reflected in the STOCK's rows
                        _absorb_user_sale(db, x, book, gone)
                    _note_once(o, 'PART CLOSED IN FYERS', f': {gone} sh')
                    _alert(db, user, o, 'manual_part_close', f'{watchpins.bare(o.symbol)}: {gone} of this position were '
                           f'closed outside the app; the app now manages the remaining {_remaining(o)} and resizes its '
                           f'stop and target.')
                    touched = 1
                    if _remaining(o) <= 0:             # (several rows: this one's whole part was sold)
                        for attr in ('stop_order_id', 'target_order_id'):
                            cancel(getattr(o, attr))
                        mark_closed(o, px, note='Closed in FYERS (its shares were sold outside the app).',
                                    reason='manual')
                        return 1
                elif mine_filled == 0:
                    _PART_CLOSE_SEEN[o.id] = gone          # first sighting: book it on the next pass...
                    # ...but shrink the legs to what FYERS holds NOW: always safe (the stop then covers exactly the
                    # shares held), and it closes the window in which a triggered stop would oversell.
                    held = _remaining(o) - gone       # (one row: what FYERS holds; several: this row's own part)
                    for attr in (('stop_order_id', 'target_order_id') if held > 0 else ()):
                        bid = getattr(o, attr)
                        row = (fresh or {}).get(bid) if bid else None
                        if not row or row.get('status') != 'pending' or int(row.get('qty') or 0) <= held:
                            continue
                        try:
                            if attr == 'stop_order_id':
                                modify_stop_leg(app_id, token, bid, row=row, qty=held, symbol=_fy_symbol(o.symbol))
                            elif row.get('type') == 1 and (row.get('limit_price') or o.target):
                                modify_live_order(app_id, token, bid, order_type=1, qty=held,
                                                  limit_price=float(row.get('limit_price') or o.target),
                                                  symbol=_fy_symbol(o.symbol))
                            touched = 1
                        except LegNotAStop:
                            pass
                        except OrderError as e:
                            _note_once(o, 'LEG SHRINK FAILED', f': {str(e)[:40]}')
                else:
                    _PART_CLOSE_SEEN.pop(o.id, None)       # one of our own orders filled: not a manual close
            else:
                _PART_CLOSE_SEEN.pop(o.id, None)
    return touched


def _signal_still_valid(db: Session, user: User, o: Order, cache: dict | None = None) -> tuple[bool, str]:
    """Is the signal a semi ticket was prepared from still standing? A provisional RETEST_READY can be overturned
    seconds later by its official candle (2026-12-16 GLENMARK: R:R 1.25 on the live bar, 0.33 on the official
    one -> RISK_FAIL 17 s later), and a ticket must not be fired after that. ORB: the stock must still be
    RETEST_READY (or CONFIRMED for the CONFIRMED trigger) on the same side; SMC: still an opportunity with a plan
    on the same side. An unreadable radar counts as NOT valid (never fire on a signal we cannot see)."""
    from radar.utils import load_config
    sym = watchpins.bare(o.symbol)
    key = (user.id, o.source)
    try:
        if o.source == 'auto_smc':
            if cache is None or key not in cache:
                st = scanners.smc_state(db, user) or {}
                if st.get('offline') or 'opportunities' not in st:
                    return False, 'the signal could not be checked (the SMC radar is not readable)'
                rows = {watchpins.bare(x.get('symbol') or ''): x for x in (st.get('opportunities') or [])}
                if cache is not None:
                    cache[key] = rows
            else:
                rows = cache[key]
            x = rows.get(sym)
            if x is None:
                # Off the list can be a score flicker under the radar's floor as much as a withdrawal.
                return False, 'the signal could not be checked (the stock is not on the SMC radar right now)'
            side = (x.get('trade') or {}).get('side')
            if side is None:
                # No plan right now (price in the equilibrium zone for a moment, e.g. moving in the trade's favour):
                # not a withdrawal - never cancel and block the day on a flicker.
                return False, 'the signal could not be checked (the SMC setup has no plan at this moment)'
            return (True, '') if side == o.side else (False, 'the SMC setup now points the other way')
        if cache is None or key not in cache:
            st = scanners.radar_state(db, user) or {}
            if (st.get('data_mode') != 'live' or st.get('offline') or st.get('warming') or st.get('fallback')
                    or 'all' not in st):
                # timeout, warming up, or the household's shared feed (another engine's view): unreadable
                return False, 'the signal could not be checked (the radar is not readable right now)'
            rows = {watchpins.bare(r.get('symbol') or ''): r for r in (st.get('all') or [])}
            if cache is not None:
                cache[key] = rows
        else:
            rows = cache[key]
        r = rows.get(sym)
        if r is None:
            return False, 'the signal could not be checked (the stock is not on the radar right now)'
        sdata = user_settings(user.settings.data if user.settings else None)
        cfg = load_config()
        trigger = str(sdata.get('auto_trade_trigger', cfg.get('auto_trade_trigger', 'RETEST_READY')) or 'RETEST_READY').upper()
        ok_states = ('RETEST_READY', 'CONFIRMED') if trigger == 'CONFIRMED' else ('RETEST_READY',)
        state = r.get('underlying_state') or r.get('state')
        withdrawn_now = state == 'CONFIRMED' and bool(r.get('retest_withdrawn'))
        if state in ok_states and r.get('side') == o.side and not withdrawn_now:
            if r.get('provisional'):
                # Not withdrawn - just not confirmed by FYERS's official candle yet (~15-20 s): refuse, keep it.
                return False, ("the signal could not be checked yet (FYERS's official candle has not confirmed it; "
                               'try again in a few seconds)')
            return True, ''
        why = r.get('reason') or ''
        return False, f"the signal was withdrawn (now {state or 'not on the radar'}{': ' + why if why else ''})"
    except Exception as e:
        return False, f'the signal could not be checked ({type(e).__name__})'


def _declined_today(db: Session, user: User, source: str) -> dict:
    """{(bare symbol, side): when (naive UTC)} for today's semi tickets the user SKIPPED or that were cancelled
    because their signal was withdrawn. The engine must not prepare the same signal again: on 2026-12-16 a
    skipped SWIGGY ticket was re-prepared on the very next pass."""
    from datetime import timedelta as _td, timezone as _tz
    from radar.utils import IST, now_ist
    if getattr(user, 'sim_enabled', 0):
        return {}                                        # practice simulation re-enters by design
    today = now_ist().date()
    lo = datetime(today.year, today.month, today.day, tzinfo=IST).astimezone(_tz.utc).replace(tzinfo=None)
    out: dict = {}
    for o in db.query(Order).filter(Order.user_id == user.id, Order.source == source,
                                    Order.status == 'cancelled', Order.created_at >= lo,
                                    Order.created_at < lo + _td(days=1)).all():
        note = o.note or ''
        if (o.exit_reason in ('skipped', 'withdrawn') or '[SKIPPED]' in note
                or 'signal withdrawn before confirmation' in note) and _ist_date(o.created_at) == today:
            k = (watchpins.bare(o.symbol), o.side)
            when = o.closed_at or o.created_at
            if k not in out or when > out[k]:
                out[k] = when
    return out


def _same_signal(row: dict, declined_at) -> bool:
    """True when the radar row is the signal that was declined: it has not changed state since then. A row
    that changed state after the decline (a new retest later in the day) is a new signal and may be traded."""
    from datetime import timezone
    ts = row.get('state_changed_at')
    if not ts or declined_at is None:
        return True                                     # unknown: treat as the same signal (never re-nag)
    try:
        t = datetime.fromisoformat(str(ts))
        t = t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t
    except ValueError:
        return True
    return t <= declined_at


def _expire_awaiting(db: Session) -> int:
    """A semi-mode ticket nobody confirmed must not stay confirmable: cancel it once it is from an earlier
    day, the user's square-off time has passed, or the signal it was prepared from has been withdrawn."""
    from radar.utils import now_ist, load_config
    rows = db.query(Order).filter(Order.status == 'awaiting').all()
    if not rows:
        return 0
    cfg, now = load_config(), now_ist()
    n = 0
    cache: dict = {}
    for o in rows:
        if _pass_must_stop():
            break                          # lease lost / shutting down
        user = db.get(User, o.user_id)
        sdata = user_settings(user.settings.data if (user and user.settings) else None)
        # The square-off time (config default 15:00), never later than 15:19: an unconfirmed ticket must not be
        # confirmable after the session's own square-off.
        cutoff = _trading_times(sdata, cfg)[1]          # the same clamped square-off the engine uses everywhere
        if o.source == 'auto' and _orb_entry_cutoff_on(cfg):
            cutoff = _trading_times(sdata, cfg)[0]      # an ORB ticket is an ENTRY: it ends at the new-trade cutoff
        why_cancel = None
        if _ist_date(o.created_at) != now.date() or now.strftime('%H:%M') >= cutoff:
            why_cancel = ' [not confirmed in time]'
        elif user is not None and o.source in ('auto', 'auto_smc'):
            ok, why = _signal_still_valid(db, user, o, cache)
            if not ok and 'could not be checked' not in why:
                why_cancel = f' [signal withdrawn before confirmation: {why}]'
        if why_cancel:
            # Only while it is STILL awaiting: a Confirm may have claimed it (awaiting -> pending) and sent it to
            # the broker while this pass was reading the radar; overwriting that would orphan a live order.
            upd = {'status': 'cancelled', 'closed_at': datetime.utcnow(), 'note': ((o.note or '') + why_cancel)[:255]}
            if 'signal withdrawn' in why_cancel:
                upd['exit_reason'] = 'withdrawn'       # survives a note cut at 255 (_declined_today)
            got = db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting').update(
                upd, synchronize_session=False)
            n += got
            if got:
                decision_log.ticket_withdrawn(db, o, why_cancel, cache)   # pure recording; never raises
    if n:
        db.commit()
    return n


_ORB_LIMIT_CANCEL_SENT: dict = {}     # order id -> monotonic time the expiry cancel was last sent (live)
# order id -> when the LATEST order-book read (start of the read) showed this live ORB limit working with NO fill:
# such a limit is not "in flight" for hand-position detection (_manual_positions). Set / cleared by _sync_live (the
# order engine) on every book read; absent = unknown (another process, a partial fill) = in flight.
_ORB_UNFILLED_SEEN: dict = {}
_ORB_CANCEL_TIMES: list = []          # monotonic times of the ORB-limit cancels sent (all users): a global rate cap
_ORB_CANCEL_MAX, _ORB_CANCEL_WINDOW = 5, 10.0     # at most 5 such cancels per 10 s across the engine
_ORB_UNREADABLE_SINCE: dict = {}      # order id -> monotonic time its signal first could not be checked
_ORB_UNREADABLE_ALERT_SECONDS = 600


def _expire_orb_limits(db: Session, cfg: dict | None = None) -> int:
    """An ORB entry is a LIMIT at the OR edge that waits for the price to come back to it - never chased. It must not
    still be waiting when new entries stop for the day: a fill after the user's `new_trade_cutoff` (default 14:30) would
    be a new trade after the cutoff. So an UNFILLED ORB limit (source 'auto', order_type 'limit', status pending) is
    cancelled at that cutoff, or when it is from an earlier day. Paper: the row is cancelled here. Live: the broker
    is asked to cancel (at most every 30 s per order); the row follows the order book (_sync_live), so a fill that
    raced the cancel is still booked. Practice simulation rows are left to the simulation. Key
    `orb_limit_expire_at_entry_cutoff` (default on); off = the limit waits until the square-off cancels it.
    Also cancelled when the user's ORB midday no-entry window (orb_no_entry_start/end) begins: no new ORB trade may
    open inside it (final review O2)."""
    from radar.utils import now_ist, load_config
    cfg = cfg if cfg is not None else load_config()
    at_cutoff = bool(cfg.get('orb_limit_expire_at_entry_cutoff', True))
    rows = (db.query(Order).filter(Order.status == 'pending', Order.source == 'auto', Order.order_type == 'limit',
                                   Order.sim == 0).all())
    if not rows:
        return 0
    now = now_ist()
    n = 0
    for o in rows:
        if _pass_must_stop():
            break                          # lease lost / shutting down: the lease holder cancels, not us
        user = db.get(User, o.user_id)
        sdata = user_settings(user.settings.data if (user and user.settings) else None)
        cutoff = _trading_times(sdata, cfg)[0]
        if at_cutoff and (_ist_date(o.created_at) != now.date() or now.strftime('%H:%M') >= cutoff):
            why = 'ORB limit unfilled at the new-trade cutoff'
        elif _in_no_entry_window(sdata, cfg, sim=False):
            # The owner's midday no-entry window: "no NEW ORB trade is opened in it" - a resting limit filling inside
            # it would be one. Cancelled when the window starts (a later signal places a fresh one after it).
            why = 'ORB limit unfilled at the start of the midday no-entry window'
        else:
            continue
        if o.mode == 'live':
            n += _cancel_orb_limit_live(db, user, o, why)
            continue
        n += _cancel_orb_row(db, o, why)
    if n:
        db.commit()
    return n


_SIG_RE = None


def _orb_sig_tag(entry, stop) -> str:
    """The engine's ticket an ORB row was placed from, kept in its note: the signal identity used by replace-don't-stack."""
    return f'[sig {float(entry)!r}/{float(stop)!r}]'


def _orb_sig(o: Order):
    """(entry, stop) of the signal an ORB row was placed from, or None (rows placed before this tag existed)."""
    global _SIG_RE
    import re
    _SIG_RE = _SIG_RE or re.compile(r'\[sig ([0-9.eE+-]+)/([0-9.eE+-]+)\]')
    m = _SIG_RE.search(o.note or '')
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def _orb_replaceable(old, side, entry, stop):
    """`old` when a resting ORB row may be REPLACED by the signal (entry, stop): same side, the row is exactly what the
    engine sent (the owner has not edited its entry or stop, no [EDITED] marker, nor confirmed it - [CONFIRMED]), and the SIGNAL differs from the one
    the row was placed from. Otherwise None (keep the row)."""
    if old is None or old.side != side:
        return None
    sig = _orb_sig(old)
    if sig is None or '[EDITED]' in (old.note or '') or '[CONFIRMED' in (old.note or '') \
            or 'CHANGED IN FYERS' in (old.note or ''):
        return None                                      # the owner acted on it (edited / confirmed): theirs
    se, ss = sig
    same = lambda a, b: abs(float(a or 0) - float(b or 0)) <= 1e-6
    if not (same(old.entry, se) and same(old.stop, ss)):
        return None                                      # the owner changed it: theirs, never replaced
    if same(entry, se) and same(stop, ss):
        return None                                      # the same signal
    return old


def _cancel_orb_row(db: Session, o: Order, why: str, exit_reason: str | None = None) -> int:
    """Cancel an UNSENT ORB row (paper working order, or a ticket still awaiting Confirm) - only while it is still
    pending / awaiting (a fill or a Confirm that won the race is never overwritten). Returns rows changed."""
    upd = {'status': 'cancelled', 'closed_at': datetime.utcnow(), 'note': ((o.note or '') + f' [{why}: cancelled]')[:255]}
    if exit_reason:
        upd['exit_reason'] = exit_reason
    got = db.query(Order).filter(Order.id == o.id, Order.status == o.status).update(upd, synchronize_session=False)
    if got:
        db.commit()
        db.refresh(o)
    return got


_REPLACED_NOTE = ' [replaced by a newer ORB signal: cancelled]'


def _claim_orb_row(db: Session, o: Order, expected_status: str) -> bool:
    """Atomically take an unsent ORB row (paper working / awaiting Confirm) out of play for a replacement: ONE
    conditional UPDATE on (id, the status it was loaded with). False when anything changed it meanwhile (a Confirm
    claimed it, a fill, an expiry) - then it is not touched."""
    got = db.query(Order).filter(Order.id == o.id, Order.status == expected_status).update(
        {'status': 'cancelled', 'closed_at': datetime.utcnow(), 'exit_reason': 'replaced',
         'note': ((o.note or '')[:255 - len(_REPLACED_NOTE)] + _REPLACED_NOTE)}, synchronize_session=False)
    db.commit()
    db.refresh(o)
    return got == 1


def _unclaim_orb_row(db: Session, o: Order, status: str) -> None:
    """Undo `_claim_orb_row` when the replacement ticket could not be placed: the old row stands again (only if it is
    still exactly as claimed - nobody else can have changed a cancelled row's state)."""
    note = (o.note or '')
    if note.endswith(_REPLACED_NOTE):
        note = note[:-len(_REPLACED_NOTE)]
    db.query(Order).filter(Order.id == o.id, Order.status == 'cancelled', Order.exit_reason == 'replaced').update(
        {'status': status, 'closed_at': None, 'exit_reason': None, 'note': note}, synchronize_session=False)
    db.commit()
    db.refresh(o)


def _cancel_orb_limit_live(db: Session, user, o: Order, why: str) -> int:
    """Ask FYERS to cancel a working live ORB limit, at most once per 30 s per order. The row is NOT changed: it follows
    the order book (_sync_live), so a fill that raced the cancel is still booked - and gets its protective stop."""
    if not o.broker_order_id or _mono() - _ORB_LIMIT_CANCEL_SENT.get(o.id, -1e9) < 30:
        return 0
    now_m = _mono()
    while _ORB_CANCEL_TIMES and now_m - _ORB_CANCEL_TIMES[0] > _ORB_CANCEL_WINDOW:
        _ORB_CANCEL_TIMES.pop(0)
    if len(_ORB_CANCEL_TIMES) >= _ORB_CANCEL_MAX:
        return 0                                         # global cap: the rest go on a later pass (FYERS rate limits)
    app_id, token = _live_creds(db, user) if user is not None else (None, None)
    if not (app_id and token):
        return 0
    _ORB_CANCEL_TIMES.append(now_m)
    _ORB_LIMIT_CANCEL_SENT[o.id] = _mono()
    _note_once(o, f'{why}: cancel sent')
    _cancel_live_entry(app_id, token, o)
    return 1


def _orb_radar_readable_again(oid) -> None:
    """The radar answered for this order again: a later outage starts a new 10-minute clock and may alert again."""
    if _ORB_UNREADABLE_SINCE.pop(oid, None) is not None:
        _ALERTED.discard((oid, 'orb_limit_unverified'))


def _withdraw_orb_limits(db: Session, cfg: dict | None = None) -> int:
    """A working ORB limit (auto, or a semi ticket the user confirmed) whose SETUP has been withdrawn - the radar
    no longer shows the signal it was placed from (EXPIRED after a runaway, RETRACTED after a close through the stop,
    FAILED, the other side) - must not stay at the exchange and open a position on a dead setup later (nor hold a
    position slot). Same check as an unconfirmed ticket (`_signal_still_valid`); an unreadable radar or a not-yet-
    official signal changes nothing. Paper: the row is cancelled. Live: FYERS is asked to cancel (throttled) and the
    row follows the order book. Key `orb_entry_limit_at_level` (the limit rules); practice rows are left alone."""
    from radar.utils import load_config
    cfg = cfg if cfg is not None else load_config()
    if not _orb_limit_rules(cfg):
        return 0
    rows = (db.query(Order).filter(Order.status == 'pending', Order.source == 'auto', Order.order_type == 'limit',
                                   Order.sim == 0).all())
    n = 0
    cache: dict = {}
    for o in rows:
        if _pass_must_stop():
            break                          # lease lost / shutting down: the lease holder withdraws, not us
        if o.filled_at:
            continue
        user = db.get(User, o.user_id)
        if user is None:
            continue
        ok, why = _signal_still_valid(db, user, o, cache)
        if ok:
            _orb_radar_readable_again(o.id)
            continue
        if 'could not be checked' in why:
            # Orders stay working (until the cutoff) by design when the radar cannot be read; after 10 minutes of
            # that the owner is told once, so they can check the working orders themselves.
            since = _ORB_UNREADABLE_SINCE.setdefault(o.id, _mono())
            if _mono() - since >= _ORB_UNREADABLE_ALERT_SECONDS:
                _alert(db, user, o, 'orb_limit_unverified',
                       f'{watchpins.bare(o.symbol)}: the ORB limit order ({o.side} @ {o.entry}) is still working, but the '
                       'radar has not been readable for 10 minutes, so whether its setup still stands cannot be checked. '
                       'It stays working until your new-trade cutoff unless you cancel it.')
            continue
        _orb_radar_readable_again(o.id)
        if o.mode == 'live':
            n += _cancel_orb_limit_live(db, user, o, f'ORB setup withdrawn ({why[:60]})')
        else:
            n += _cancel_orb_row(db, o, f'ORB setup withdrawn: {why[:80]}', 'withdrawn')
    return n


def _note_once(o: Order, marker: str, detail: str = '') -> None:
    """Append a marker to the order note only if it is not already there (a retry every sync must not
    fill the 255-char note and push the first failure out of view)."""
    if marker not in (o.note or ''):
        o.note = ((o.note or '') + f' [{marker}{detail}]')[:255]


def _leg_reply_pending(o: Order, kind: str) -> bool:
    """True while THIS leg (stop or target) was sent, got no reply, and is still inside the wait window. The
    time is its own column on the row (stop_sent_at / target_sent_at), so it survives a restart and is seen
    by every process."""
    sent = getattr(o, f'{kind}_sent_at', None)
    return isinstance(sent, datetime) and _age(sent) < _LEG_UNCERTAIN_GRACE


def _place_protective_legs(app_id, token, o: Order, book: dict | None = None, qty: int | None = None,
                           qty_target: int | None = None) -> bool:
    """After a LIVE entry fills, make sure the real protective STOP (SL-market) and TARGET (limit) orders
    exist at the broker. Each leg carries its own tag (rr<id>s / rr<id>t).
      - A leg whose earlier reply was lost is looked up in the order book by that tag and adopted. While it
        has not shown up yet we WAIT (_LEG_UNCERTAIN_GRACE) rather than send again: the book can lag a
        pass behind, and a second stop of full size would sell double when both trigger.
      - A definite broker refusal is counted (_STOP_LEG_REJECTS); a rate limit or an unreachable broker is
        not a refusal and is simply retried.
    Stop and target are handled independently. Returns True when the stop leg is in place."""
    from .broker_orders import place_exit_leg, OrderError, BrokerUncertain, BrokerUnavailable, RateLimited
    if not o.stop:
        return False
    sym = _fy_symbol(o.symbol)
    # qty None = the row's full size. A quantity given as 0 or less means nothing is left to cover (the account is
    # flat, or the user's own orders cover it all): nothing is placed - never a full-size leg by default.
    leg_qty = o.qty if qty is None else max(0, int(qty))
    sizes = {'stop': leg_qty, 'target': leg_qty if qty_target is None else max(0, int(qty_target))}
    _done = _booked_ids(o)                             # (a leg whose fills are already booked is never adopted again)
    by_tag = {v.get('tag'): bid for bid, v in (book or {}).items()
              if v.get('tag') and v.get('status') in ('pending', 'filled') and bid not in _done}
    for kind, attr, price, tag in (('stop', 'stop_order_id', o.stop, f'rr{o.id}s'),
                                   ('target', 'target_order_id', o.target, f'rr{o.id}t')):
        if getattr(o, attr) or not price:
            continue
        if sizes[kind] <= 0:
            continue                                 # nothing left to cover (one book: the user's own orders do)
        if tag in by_tag:
            setattr(o, attr, by_tag[tag])            # placed earlier, reply lost: adopt, don't re-place
            continue
        if _leg_reply_pending(o, kind):
            continue                                 # sent with no reply moments ago: give the book time
        try:
            setattr(o, attr, place_exit_leg(app_id, token, symbol=sym, pos_side=o.side, qty=sizes[kind],
                                            kind=kind, price=price, order_tag=tag))
            if kind == 'stop':
                _STOP_PLACE_REFUSALS.pop(o.id, None)
        except BrokerUncertain:
            setattr(o, f'{kind}_sent_at', datetime.utcnow())   # on the row: survives a restart, seen by the web pod
            _note_once(o, f'{kind.upper()} LEG UNCONFIRMED')
        except (RateLimited, BrokerUnavailable) as e:
            _note_once(o, f'{kind.upper()} LEG DEFERRED', f': {str(e)[:40]}')   # not a refusal: retry
        except OrderError as e:
            _note_once(o, f'{kind.upper()} LEG FAILED', f': {str(e)[:40]}')
            if kind == 'stop':
                _STOP_PLACE_REFUSALS[o.id] = _STOP_PLACE_REFUSALS.get(o.id, 0) + 1
    return bool(o.stop_order_id)


_COST_STOP_SENT: dict = {}   # order id -> cost-stop trigger sent with an uncertain reply (confirmed from the book)


def _live_orb_cost_stop(db: Session, app_id, token, o: Order, book: dict, px: float | None, cfg: dict) -> int:
    """LIVE side of the ORB cost stop (_orb_cost_stop): move the real stop leg's trigger at FYERS. Only when the
    position is settled - open, no exit in flight, its stop leg working at the broker for the whole position, and the
    user's own orders not covering it. The leg is read FRESH from FYERS and the row reloaded right before the
    modify, and nothing is sent unless the broker's trigger is still the row's original stop: a stop the user moved
    (in FYERS or in the app, either way, even a moment ago) is theirs and is never overwritten. The row changes only
    once FYERS has taken the modify; a refusal is noted and retried next pass, and the old stop stays working
    meanwhile, so the position is never unprotected."""
    from .broker_orders import modify_stop_leg, LegNotAStop, OrderError, BrokerUncertain, _tick
    if o.status != 'open' or o.exit_order_id or not o.stop_order_id or o.id in _FLAT_WAITS \
            or o.id in _COVERED_BY_USER:
        return 0
    leg = book.get(o.stop_order_id)
    if not leg or leg.get('status') != 'pending' or int(leg.get('filled_qty') or 0):
        return 0
    sym = _fy_symbol(o.symbol)

    def trig(v):
        try:
            return float(v.get('stop_price') or 0) or None
        except (TypeError, ValueError):
            return None

    sent = _COST_STOP_SENT.get(o.id)
    if sent is not None:                               # an earlier modify's reply was lost: did it take?
        cur = trig(leg)
        if cur is not None and abs(cur - _tick(sent, sym)) < 1e-6:
            _COST_STOP_SENT.pop(o.id, None)
            o.stop, o.be_moved = cur, 1
            _note_once(o, 'STOP TO COST', f' {cur:g}')
            return 1
    if _orb_cost_stop(o, px, cfg) is None:             # cheap check on the pass's copy first
        return 0
    try:
        db.refresh(o)                                  # a stop edited in the app (web pod) a moment ago
    except Exception:
        return 0
    new = _orb_cost_stop(o, px, cfg)
    if new is None or o.status != 'open' or o.exit_order_id:
        return 0
    leg = fetch_orderbook_after(app_id, token).get(o.stop_order_id)
    if not leg or leg.get('status') != 'pending' or int(leg.get('filled_qty') or 0) or leg.get('type') not in (3, 4):
        return 0
    cur = trig(leg)
    if cur is None or abs(cur - _tick(float(o.stop), sym)) > 1e-6:
        return 0                                       # the user moved it in FYERS: theirs (adopted by the sync)
    try:
        modify_stop_leg(app_id, token, o.stop_order_id, row=leg, trigger=new, symbol=sym)
    except LegNotAStop:
        return 0                                       # it has triggered: the fill sync books it
    except BrokerUncertain:
        _COST_STOP_SENT[o.id] = new                    # may have gone through: the next book tells
        return 0
    except OrderError as e:
        _note_once(o, 'COST STOP FAILED', f': {str(e)[:40]}')
        return 1
    _COST_STOP_SENT.pop(o.id, None)
    o.stop = new
    o.be_moved = 1
    _note_once(o, 'STOP TO COST', f' {new:g}')
    return 1


def _cost_stop_due(db: Session, user: User, live: list, cfg: dict) -> bool:
    """A live ORB position has reached its cost-stop point and is not moved yet: sync it on THIS pass, not the slower
    cadence (a quick spike to +0.5R must move the stop as it does in paper and the study)."""
    rows = [o for o in live if o.status == 'open' and o.source == 'auto' and not o.be_moved and o.stop_order_id]
    if not rows or not float((cfg or {}).get('orb_cost_stop_at_r', 0) or 0):
        return False
    pm = _price_map(db, user) or {}
    return any(o.id in _COST_STOP_SENT or _orb_cost_stop(o, pm.get(watchpins.bare(o.symbol)), cfg) is not None
               for o in rows)


def _modify_live_targets(db: Session, user: User, positions: list[Order], prev: dict | None = None) -> None:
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
        # Can't reach the broker this pass: the broker still has the old price, so the rows must say so (never
        # locked - only a change the user makes in FYERS locks a target).
        for p in positions:
            if prev and p.id in prev:
                p.target = prev[p.id]
        db.commit()
        return
    from .broker_orders import BrokerUncertain
    for p in positions:
        try:
            modify_live_order(app_id, token, p.target_order_id, order_type=1, limit_price=float(p.target),
                              symbol=_fy_symbol(p.symbol))
        except BrokerUncertain:
            # It may have gone through: the order book tells. If it shows the OLD price, that is our own modify not
            # taking - the row goes back to it WITHOUT locking (only a user's change in FYERS locks a target).
            if prev and p.id in prev and prev[p.id] is not None:
                _TARGET_BEFORE_OWN_MODIFY[str(p.target_order_id)] = float(prev[p.id])
        except OrderError as e:
            p.note = ((p.note or '') + f' [TARGET MODIFY FAILED: {str(e)[:40]}]')[:255]
            if prev and p.id in prev:
                p.target = prev[p.id]          # the broker still has the old price: the row must say so (unlocked)
    db.commit()


_PARITY_TOLERANCE = 1.0      # rupees (at least; plus a paisa per share traded for FYERS's 2-decimal averages)
_PARITY_LAG_SECONDS = 10     # a positions snapshot must be this much newer than the symbol's latest fill/close
_PARITY_SEEN: dict = {}      # (user id, symbol) -> (snapshot ts, rounded gap) seen on the previous fresh snapshot


def _pnl_parity_check(db: Session, user: User, snap: dict, book: dict) -> list:
    """The app's P&L must match FYERS's. For each cash-equity intraday symbol where TODAY's account trades were all
    the app's (every order in the book for it carries an app tag rr...), compare FYERS's realised P&L with the app's
    gross realised P&L (closed rows + the booked part of open rows). A false alarm would teach the user to ignore
    the real one, so a symbol is only compared when the picture is settled:
      * none of its rows has an exit in flight or a stop/target/exit fill the app has not booked yet;
      * the positions snapshot is newer than the symbol's latest fill or close (plus a lag) - a cached snapshot
        from before a stop fill would otherwise show FYERS 0 against the app's booked loss;
      * the same gap is seen on TWO consecutive fresh snapshots.
    Only then is the gap (above max(Rs 1, a paisa per share traded)) noted on the latest row and alerted once per
    day per symbol. Returns the mismatches [(symbol, app, fyers)].
    A stock the user ALSO traded by hand in FYERS (one book: adopted / merged positions, hand closes) is compared too,
    once it is settled for good: FYERS lists it flat, every row of it is closed, and every intraday fill in today's
    order book is on those rows (bought = sold = the rows' shares; a hand round trip that never became a row leaves
    the rows a part of the stock's trades - not compared). There a gap means a row was priced approximately."""
    from datetime import timedelta as _td, timezone as _tz
    from radar.utils import IST, now_ist
    per = snap.get('eq_per_symbol')
    if not per:
        return []
    try:
        snap_at = _snap_taken_at(snap)
    except (TypeError, ValueError):
        return []
    today = now_ist().date()
    lo = datetime(today.year, today.month, today.day, tzinfo=IST).astimezone(_tz.utc).replace(tzinfo=None)
    rows = db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                  Order.created_at >= lo, Order.created_at < lo + _td(days=1)).all()
    by_sym: dict = {}
    hand_rows: dict = {}                               # every row that held shares, adopted ones without an entry id too
    for o in rows:
        if o.broker_order_id is not None:
            by_sym.setdefault(watchpins.bare(o.symbol), []).append(o)
        if o.status in ('pending', 'open', 'closed'):
            hand_rows.setdefault(watchpins.bare(o.symbol), []).append(o)
    manual_syms = {watchpins.bare(str(v.get('symbol') or '')) for v in (book or {}).values()
                   if v.get('symbol') and not str(v.get('tag') or '').startswith('rr')}
    out = []
    for sym, info in per.items():
        mine = by_sym.get(sym)
        key = (user.id, sym)
        if sym in manual_syms:
            mine = hand_rows.get(sym)
            if not mine or not _hand_stock_settled(sym, mine, info, book):
                _PARITY_SEEN.pop(key, None)
                continue
        if not mine:
            _PARITY_SEEN.pop(key, None)
            continue
        unsettled = any(o.exit_order_id or o.status == 'pending' or (o.status == 'open' and any(
            int((book.get(bid) or {}).get('filled_qty') or 0) > 0 for bid in (o.stop_order_id, o.target_order_id)
            if bid)) for o in mine)
        latest = max((t for o in mine for t in (o.filled_at, o.closed_at) if t), default=None)
        if unsettled or (latest is not None and snap_at < latest + _td(seconds=_PARITY_LAG_SECONDS)):
            _PARITY_SEEN.pop(key, None)
            continue
        app = sum(float((o.gross_pnl if o.gross_pnl is not None else o.pnl) or 0) for o in mine if o.status == 'closed')
        app += sum(float(o.booked_pnl or 0) for o in mine if o.status == 'open')
        fy = float(info.get('realized') or 0)
        traded = sum(int(o.qty or 0) for o in mine)
        if abs(app - fy) <= max(_PARITY_TOLERANCE, 0.01 * traded):
            _PARITY_SEEN.pop(key, None)
            continue
        gap = round(app - fy, 2)
        prev = _PARITY_SEEN.get(key)
        if not prev or prev[0] == snap.get('ts') or prev[1] != gap:
            _PARITY_SEEN[key] = (snap.get('ts'), gap)       # first fresh sighting (or a new value): confirm next time
            continue
        last = max(mine, key=lambda o: o.id)
        _note_once(last, 'P&L DIFFERS FROM FYERS', f': app {app:.2f} vs FYERS {fy:.2f}')
        from types import SimpleNamespace
        _alert(db, user, SimpleNamespace(id=f'parity-{user.id}-{today.isoformat()}-{sym}'), 'pnl_parity',
               f'{sym}: the app shows realised P&L {app:.2f} but FYERS shows {fy:.2f} for today. FYERS is the '
               f'authoritative figure; check the trade in the FYERS app.')
        out.append((sym, round(app, 2), round(fy, 2)))
    if out:
        db.commit()
    return out


def _hand_stock_settled(sym: str, rows: list, info: dict, book: dict) -> bool:
    """A stock the user traded by hand today can be compared with FYERS: FYERS lists it flat, every row of it is closed,
    and today's intraday fills in it are exactly the rows' shares on both sides (nothing traded outside a row)."""
    if int((info or {}).get('net_qty') or 0) != 0 or any(o.status != 'closed' for o in rows):
        return False
    bought = sold = 0
    for v in (book or {}).values():
        if watchpins.bare(str(v.get('symbol') or '')) != sym:
            continue
        if str(v.get('product') or 'INTRADAY').upper() not in _INTRADAY_BOOK:
            continue
        f = int(v.get('filled_qty') or 0)
        if int(v.get('side') or 0) == 1:
            bought += f
        else:
            sold += f
    held = sum(int(o.qty or 0) for o in rows)
    return bought == sold == held and held > 0


_TRUE_PRICED: dict = {}         # broker order id -> (filled qty, true average) already read from the trade book


def _true_fill_prices(app_id, token, orders: list, book: dict) -> bool:
    """Replace the order book's TRUNCATED `traded_price` with the trade book's true average for every order this pass
    may book a fill from (a pending entry that has filled, an open row's stop/target/exit with fills). The trade
    book is read at most ONCE per pass and only when such an order exists; if it can't be read the order book's
    price is kept (accurate to within a paisa per share). Returns True if the trade book was read."""
    from .broker_orders import fetch_trade_averages, OrderError
    want = set()
    for o in orders:
        ids = [o.broker_order_id] if o.status == 'pending' else \
              [o.stop_order_id, o.target_order_id, o.exit_order_id] if o.status == 'open' else []
        for bid in ids:
            info = book.get(bid) if bid else None
            # A fill is priced now when the order is done (filled, or cancelled/rejected with fills - those are
            # booked this pass). A leg sitting part-filled is not booked yet: no trade book read for it every pass.
            if info and int(info.get('filled_qty') or 0) > 0 and info.get('status') in ('filled', 'cancelled',
                                                                                          'rejected'):
                want.add(bid)
    for bid in list(want):
        # Already priced in this process for the same filled quantity (a finished leg on a row that stays open, e.g.
        # one book: our target filled, the user's own order still working): reuse it - no trade book read every pass.
        seen = _TRUE_PRICED.get(bid)
        if seen and seen[0] == int(book[bid].get('filled_qty') or 0):
            book[bid] = {**book[bid], 'traded_price': seen[1]}
            want.discard(bid)
    if not want:
        return False
    try:
        avgs = fetch_trade_averages(app_id, token)
    except OrderError:
        return False
    for bid in want:
        # Only when the trade book has exactly the fills the order book reports (else it is mid-update: keep it).
        if bid in avgs and bid in book and int(avgs[bid][0]) == int(book[bid].get('filled_qty') or 0):
            book[bid] = {**book[bid], 'traded_price': avgs[bid][1]}
            _TRUE_PRICED[bid] = (int(avgs[bid][0]), avgs[bid][1])
    return True


_FLAT_STOCK_SEEN: dict = {}     # (user id, bare symbol) -> consecutive passes FYERS listed the stock flat after a close-all


def _left_user_orders(db: Session, user: User, app_id, token, o: Order, book: dict, get_net, done: set) -> bool:
    """BACKSTOP after square-off / the daily loss limit closed every row of a stock (one book): if FYERS lists that stock
    FLAT on two passes in a row, the user's own intraday exit-side orders that were ALREADY WORKING when the close-all
    began (recorded then, or placed earlier per FYERS's orderDateTime) and are still working would open a reverse
    position with no stop - cancel them and list each one. Never an order placed after the close-all; only within
    2 minutes of the close; only for a live user with two-way sync on NOW, in market hours; once per stock per pass.
    Returns True while it is still watching."""
    from .broker_orders import cancel_live_order, OrderError
    from radar.utils import now_ist, IST
    from datetime import timezone as _tz
    if o.exit_reason not in _CLOSE_ALL_REASONS or not o.closed_at or _age(o.closed_at) > _BACKSTOP_SECONDS:
        return False
    if not (_is_live(user) and _book_hours() and _one_book(user)):
        return False
    sym = watchpins.bare(o.symbol)
    key = (o.user_id, sym)
    if sym in done:
        return False                                   # this stock was looked at in this pass already
    done.add(sym)
    if any(watchpins.bare(x.symbol) == sym for x in db.query(Order).filter(
            Order.user_id == o.user_id, Order.mode == 'live', Order.status == 'open').all()):
        return False                                   # another row still holds it: not a whole-stock close
    rec = _CLOSE_ALL_SEEN.get(key) or {}
    began = rec.get('at')
    if began is None and o.exit_sent_at:
        began = o.exit_sent_at.replace(tzinfo=_tz.utc).astimezone(IST)   # (no record, e.g. after a restart)
    stops, targets = _user_protective_orders(book, sym, o.side, set())
    left = [(bid, v) for bid, v in stops + targets if bid in rec.get('ids', set()) or _placed_before(v, began)]
    if not left:
        _FLAT_STOCK_SEEN.pop(key, None)
        return False
    positions = get_net()
    row = (positions or {}).get(sym) if positions is not None else None
    if row is None or int(row.get('net_qty') or 0) != 0:
        _FLAT_STOCK_SEEN.pop(key, None)                # unknown / not flat: never act
        return True
    n = _FLAT_STOCK_SEEN[key] = _FLAT_STOCK_SEEN.get(key, 0) + 1
    if n < 2:
        return True                                    # one flat read (this pass): confirm on the next pass
    _FLAT_STOCK_SEEN.pop(key, None)
    done_ = []
    for bid, v in left:
        try:
            cancel_live_order(app_id, token, bid)
            _OWN_CANCELS.add(bid)
            done_.append(f"{v.get('qty')}@{v.get('stop_price') or v.get('limit_price')}")
        except OrderError:
            pass
    if done_:
        from types import SimpleNamespace
        _alert(db, user, SimpleNamespace(id=f'left-{o.user_id}-{sym}-{"-".join(sorted(b for b, _ in left))}'),
               'user_orders_left', f'{sym}: every position in this stock was closed ({o.exit_reason}) and FYERS shows '
               f'it flat, but your own FYERS order(s) for it placed before that were still left working - '
               f'{", ".join(done_)} - they would have opened a new position with no stop, so they were cancelled.')
    return True


_BACKSTOP_SECONDS = 120         # the backstop only looks at a stock for this long after its close-all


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
    # Consumed BEFORE the book read: an event that lands while the book is being read must still force the next pass
    # (it may not be in this book).
    _BOOK_URGENT.discard(user.id)
    book_from = datetime.utcnow()                       # (before the read: what it shows held at least from here)
    try:
        book = fetch_orderbook(own.app_id, token)        # {broker_order_id -> {status, traded_price}}
    except OrderError:
        return 0
    for o in orders:                                    # resting ORB limits this book shows working, unfilled
        v = book.get(o.broker_order_id) if (o.broker_order_id and o.status == 'pending' and _orb_limit(o)) else None
        if v is not None and v.get('status') == 'pending' and not int(v.get('filled_qty') or 0):
            _ORB_UNFILLED_SEEN[o.id] = book_from
        else:
            _ORB_UNFILLED_SEEN.pop(o.id, None)
    _true_fill_prices(own.app_id, token, orders, book)  # trade-book averages for fills booked this pass
    _ROW_LEGS[user.id] = set()
    _BOOK_FLAG.pop(user.id, None)                       # the user's two-way sync setting, read fresh once per pass
    if _one_book(user) or any(o.source == 'fyers' and o.status == 'open' for o in orders):
        _open = db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.status == 'open').all()
        _ROW_LEGS[user.id] = _open_legs(db, user.id)   # open rows, and rows closed today
        held_side = {watchpins.bare(o.symbol): (-1 if o.side == 'LONG' else 1) for o in _open}
        for bid, v in book.items():
            # A user's own exit order filling on a stock the platform holds: our legs must follow within a pass.
            fq_u = int(v.get('filled_qty') or 0)
            if (fq_u and not _app_tagged(v.get('tag')) and bid not in _ROW_LEGS[user.id]
                    and held_side.get(watchpins.bare(str(v.get('symbol') or ''))) == int(v.get('side') or 0)
                    and fq_u > _USER_FILL_SEEN.get(bid, 0)):
                _USER_FILL_SEEN[bid] = fq_u
                _BOOK_URGENT.add(user.id)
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
            elif o.status == 'pending':
                # Sent with no reply and still not in the order book. Give the broker a grace period, then
                # conclude it never arrived and release the symbol.
                age = _age(o.exit_sent_at or o.created_at)   # exit_sent_at holds the entry SEND time while pending
                if age > _UNCONFIRMED_GRACE_SECONDS:
                    o.status = 'rejected'
                    o.note = ((o.note or '') + ' [NOT FOUND AT BROKER]')[:255]
                    changed += 1

    def _net():
        nonlocal net_by_symbol
        if net_by_symbol is None:
            try:
                net_by_symbol = fetch_positions(own.app_id, token)
            except OrderError:
                return None                # unknown this pass; never read "unknown" as "flat"
        return net_by_symbol

    from radar.utils import now_ist as _now_ist
    _today = _now_ist().date()
    _backstop_done: set = set()                         # stocks the backstop looked at in THIS pass
    from radar.utils import load_config as _load_cfg
    _cost_cfg = _load_cfg() or {}                       # ORB cost stop knobs (orb_cost_stop_at_r)
    _prices: dict = {}

    def _px() -> dict:
        """Last prices for this user's stocks, read once per pass and only when a cost stop is due a check."""
        if not _prices:
            _prices.update(_price_map(db, user) or {'': None})
        return _prices

    def _sync_row(o) -> int:
        """One row of the pass; returns how many changes it made."""
        changed = 0
        info = book.get(o.broker_order_id) if o.broker_order_id else None
        if o.status == 'closed':
            if _has_flag(o, 'A') and 'ENTRY APPROXIMATE' not in (o.note or ''):
                _note_once(o, 'ENTRY APPROXIMATE', ': FYERS day average')   # the closing note replaced it
                changed += 1
            # Sweep, for the rest of the day: a closed position must leave NOTHING working at the broker, and
            # its exits must not have sold more than it held. A cancel that failed is retried; an exit attempt
            # that landed late (after another attempt already closed the row) is caught here as an overfill.
            _tags, _xp = (f'rr{o.id}s', f'rr{o.id}t'), f'rr{o.id}x'      # legs, and ANY exit attempt
            mine = {bid: v for bid, v in book.items()
                    if bid in (o.stop_order_id, o.target_order_id, o.exit_order_id)
                    or v.get('tag') in _tags or str(v.get('tag') or '').startswith(_xp)}
            alive = [bid for bid, v in mine.items() if v.get('status') == 'pending']
            for bid in alive:
                try:
                    cancel_live_order(own.app_id, token, bid)
                except OrderError:
                    pass
            sold = sum(int(v.get('filled_qty') or 0) for v in mine.values())
            covered = 0
            theirs = _own_shares_closed(o) if _row_book(o) else 0
            if theirs and sold <= int(o.qty or 0) + theirs:
                # The extra was the user's own shares. Confirmed ONCE against FYERS (not reversed) and recorded, so a
                # short the user opens by hand later today in this stock is never blamed on this old close.
                if 'own-shares cover confirmed' in (o.note or ''):
                    covered = max(covered, sold)
                elif _not_reversed(o, _net()):
                    _note_once(o, 'own-shares cover confirmed')
                    covered = max(covered, sold)
                    changed += 1
            if o.qty and sold > int(o.qty) and not (covered and sold <= covered + int(o.qty)):
                _note_once(o, f'OVERFILL {sold}/{o.qty}')
                _alert(db, user, o, 'overfill', f'{watchpins.bare(o.symbol)}: exit orders filled {sold} shares '
                       f'against a position of {o.qty}. A reverse position is open at the broker with no stop. '
                       f'Close it in the FYERS app now.')
                changed += 1
            if _left_user_orders(db, user, own.app_id, token, o, book, _net, _backstop_done):
                alive = True                               # keep sweeping this row every pass until it is settled
            (_SWEEP_DIRTY.add if alive else _SWEEP_DIRTY.discard)(o.id)
            return changed
        if o.status == 'pending' and o.broker_order_id and info is None and _ist_date(o.created_at) != _today:
            # A working entry from an earlier day: day orders do not survive the session.
            o.status, o.closed_at = 'cancelled', datetime.utcnow()
            o.note = ((o.note or '') + ' [expired: not in today\'s broker book]')[:255]
            changed += 1
            return changed
        if o.status == 'pending' and info:
            fq = int(info.get('filled_qty') or 0)
            if _resolve_entry(o, info):
                changed += 1
                db.commit()
            elif 0 < fq < max(int(info.get('qty') or 0), int(o.qty or 0)) \
                    and _age(o.exit_sent_at or o.created_at) >= _PARTIAL_ENTRY_WAIT_SECONDS:
                # (the larger of FYERS's size and the row's: the user may have raised it there, or lowered it to
                # what had already filled - either way what is held must get its stop now)
                # Part-filled and stuck: cancel the rest. The next pass sees it cancelled-with-fills and
                # turns the filled part into a protected open position.
                try:
                    cancel_live_order(own.app_id, token, o.broker_order_id)
                except OrderError:
                    pass
            elif not fq:
                changed += _adopt_entry_edit(o, info)
        if o.status == 'open':
            if o.user_fills_absorbed is None and _row_book(o):
                _absorbed(db, o, book)                  # count the user's exit fills already reflected (first sight)
            try:
                changed += _sync_open(db, user, own.app_id, token, o, book, _net)
            except OrderError as e:
                _note_once(o, 'SYNC ERROR', f': {str(e)[:40]}')
            db.commit()
            if o.status == 'open' and o.source == 'auto' and not o.be_moved and _cost_cfg.get('orb_cost_stop_at_r'):
                try:
                    changed += _live_orb_cost_stop(db, own.app_id, token, o, book,
                                                   _px().get(watchpins.bare(o.symbol)), _cost_cfg)
                except Exception as e:                  # never a reason to stop syncing; the old stop stays working
                    print(f'[order-engine] ORB cost stop skipped for order {o.id}: {type(e).__name__}: {e}')
                db.commit()
        return changed

    db.commit()                                         # the pass's work so far is saved before any row can roll back
    for o in orders:
        if _pass_must_stop():
            break                                       # lease lost / shutting down: the lease holder syncs
        try:
            changed += _sync_row(o)
            db.commit()                                 # each row's changes are saved on their own
        except Exception as e:
            # One row that cannot be handled must never stop the rest of the user's rows (their stops, their exits):
            # whatever it half-changed is rolled back, it is tried again next pass.
            db.rollback()
            print(f'[order-engine] live sync skipped for order {getattr(o, "id", None)} (user {user.id}): '
                  f'{type(e).__name__}: {e}')
    if changed:
        invalidate_funds(own.app_id)   # a fill/exit moved buying power — next sizing reads it fresh
    try:   # warm the cross-pod broker-P&L cache (TTL-gated — ~one positions call per 45s, web reads cache)
        from .broker_orders import broker_pnl_snapshot
        snap = broker_pnl_snapshot(own.app_id, token)
    except OrderError:
        snap = None
    if snap:
        try:
            _pnl_parity_check(db, user, snap, book)
        except Exception as e:                     # a check, never a reason to stop syncing
            print(f'[order-engine] P&L parity check skipped for user {user.id}: {type(e).__name__}')
    if _one_book(user) and _is_live(user) and _book_hours():
        # Only a user trading LIVE (not paper, not a practice simulation) has FYERS positions adopted and managed, and
        # only in market hours - a paper/sim user's engine pass, or an evening sim tick, never sends a real order.
        try:
            changed += _sync_book(db, user, own.app_id, token, book, snap, _net)
        except Exception as e:                     # never a reason to stop managing what is already held
            db.rollback()
            print(f'[order-engine] one-book sync skipped for user {user.id}: {type(e).__name__}: {e}')
    uid = user.id                                  # (read now: after a failure even this would touch the session)
    db.commit()                                    # the pass's work is saved before the check below
    try:
        _alert_over_risk(db, user)
    except Exception as e:                         # a message: never a reason to stop syncing
        print(f'[order-engine] over-risk check skipped for user {uid}: {type(e).__name__}')
    finally:
        # It only reads. Always given back clean: a database drop inside it (also one its helpers swallowed) must not
        # break the rest of the engine's pass.
        db.rollback()
    return changed
