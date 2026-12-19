"""One trading account, one capital (the owner's model, 2026-12-15).

A user trades intraday (ORB/SMC) and swing (delivery) out of the SAME broker account, so there is one capital
figure per account per day, and the two strategies are slices of it - never two independent amounts:

    cash_sod       LIVE:  FYERS "Limit at start of the day" = cash at the start of the day
                          (https://fyers.in/api-docs/v3/api/account/funds/, row id 9; not "Total Balance",
                          which includes pledged collateral).
                   PAPER: the paper account capital setting, minus what the open paper swing holdings
                          cost, plus the paper swing P&L already booked (the paper ledger's own cash).
    swing_value    the swing holdings at the last close (live: never more shares than FYERS holds).
    total          cash_sod + swing_value                      <- the account
    swing_target   swing share % x total                       <- what swing aims to hold (0 while swing is off)
    swing_reserved max(0, swing_target - swing_value)          <- cash kept for swing buys not yet made
    intraday       cash_sod - swing_reserved                   <- intraday risk, size and daily loss limit

Profits and losses flow back into the one pool on their own: tomorrow's FYERS cash already includes today's
booked results, and swing gains raise `total` and with it both slices. During the day, intraday sizing also
counts today's booked intraday P&L (order_engine._effective_capital) - real money, so not capped.

The figure is taken ONCE per account per day - by `refresh_all`, which the order engine runs at the START of
each pass, before it looks at any user's signals - and stored (models.AccountDay). Everything else only READS
it (`intraday_capital`, `snapshot`), so nothing is written in the middle of the engine's per-user passes.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from .models import AccountDay, User

PCT_KEY = 'swing_share_pct'


def _today() -> str:
    from radar.utils import now_ist
    return now_ist().date().isoformat()


def account_mode(user: User) -> str:
    return 'live' if (getattr(user, 'trading_mode', 'paper') or 'paper') == 'live' else 'paper'


def _settings(user: User) -> dict:
    from radar.control import user_settings
    return user_settings(user.settings.data if user.settings else None)


def swing_prefs(user: User) -> dict:
    """{mode, share_pct, share_saved}: from the user's OWN saved settings only - config.json or an admin
    change can never switch swing on or give it money. Swing off (manual) means a 0 % share."""
    mine = _settings(user)
    mode = mine.get('swing_exec_mode')
    mode = mode if mode in ('manual', 'advise', 'semi', 'auto') else 'manual'
    try:
        pct = float(mine.get(PCT_KEY)) if mine.get(PCT_KEY) not in (None, '') else 0.0
    except (TypeError, ValueError):
        pct = 0.0
    pct = min(100.0, max(0.0, pct))
    return {'mode': mode, 'share_pct': pct, 'share_saved': PCT_KEY in mine}


def _paper_capital(user: User, cfg: dict) -> float:
    try:
        return max(0.0, float(_settings(user).get('capital_inr', cfg.get('capital_inr', 0)) or 0))
    except (TypeError, ValueError):
        return 0.0


def _swing_book(db: Session, user: User, mode: str) -> tuple[float, float]:
    """(value at the last close, cost) of the user's swing holdings in `mode`. Live holdings never count more
    shares than FYERS last showed (shares sold outside the app are not the app's to count)."""
    try:
        from . import swing_orders as so
        held = so.holdings(db, user.id, mode)
        if mode == 'live':                    # the last broker read, never older than the newest fills it caps
            held = so.capped_holdings(held, so.stored_broker_cap(db, user.id, held))
        value = cost = 0.0
        cache: dict = {}
        for sym, h in held.items():
            qty = float(h['qty'])
            cost += qty * float(h['avg']) + float(h.get('cost') or 0)      # price paid + recorded buy fees
            close, _ = so._last_close(db, sym, cache)
            value += qty * float(close if close is not None else h['avg'])
        return round(value, 2), round(cost, 2)
    except Exception as e:
        print(f'[capital] swing holdings unreadable for user {user.id}: {type(e).__name__}')
        return None                          # unknown: no figure is better than one that ignores the holdings


def compute(db: Session, user: User, cfg: dict, cash_sod: float | None, source: str) -> dict:
    """The day's figures for one account, from its start-of-day cash (pure apart from reading the ledger)."""
    mode = account_mode(user)
    book = _swing_book(db, user, mode)
    if book is None:
        return None
    value, cost = book
    if mode == 'paper':
        booked = 0.0
        try:
            from . import swing_orders as so
            booked = float(so.realized(db, user.id, 'paper') or 0)
        except Exception:
            pass
        cash_sod, source = max(0.0, _paper_capital(user, cfg) - cost + booked), 'paper capital setting'
    cash_sod = max(0.0, float(cash_sod or 0))
    prefs = swing_prefs(user)
    share = prefs['share_pct'] if prefs['mode'] in ('advise', 'semi', 'auto') else 0.0
    total = cash_sod + value
    target = total * share / 100.0
    reserved = max(0.0, target - value)
    return {'day': _today(), 'mode': mode, 'source': source, 'cash_sod': round(cash_sod, 2),
            'swing_value': value, 'swing_cost': cost, 'total': round(total, 2), 'swing_share_pct': share,
            'swing_target': round(target, 2), 'swing_reserved': round(reserved, 2),
            'intraday': round(max(0.0, cash_sod - reserved), 2)}


def _row_dict(r: AccountDay) -> dict:
    return {'day': r.day, 'mode': r.mode, 'source': r.source, 'cash_sod': r.cash_sod, 'swing_value': r.swing_value,
            'swing_cost': r.swing_cost, 'total': r.total, 'swing_share_pct': r.swing_share_pct,
            'swing_target': r.swing_target, 'swing_reserved': r.swing_reserved, 'intraday': r.intraday}


def stored(db: Session, user: User, day: str | None = None) -> dict | None:
    r = (db.query(AccountDay).filter_by(user_id=user.id, day=day or _today(), mode=account_mode(user)).first())
    return _row_dict(r) if r is not None else None


def refresh_user(db: Session, user: User, cfg: dict) -> dict | None:
    """Take today's figure for one LIVE account if it is not taken yet: one FYERS funds call per account per day
    (none while there is no login today). Commits its own row. Returns the day's figures, or None."""
    if account_mode(user) != 'live' or getattr(user, 'sim_enabled', 0):
        return None
    have = stored(db, user)
    if have is not None:
        return have
    from . import broker_orders
    from .order_engine import _live_creds
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return None
    if _swing_book(db, user, 'live') is None:
        return None                         # ledger unreadable: no broker call spent on a figure we can't finish
    try:
        cash, source = broker_orders.fetch_day_capital(app_id, token)
    except Exception as e:
        print(f'[capital] FYERS funds unreadable for user {user.id}: {type(e).__name__}')
        return None
    if cash <= 0 and _hhmm() < _ZERO_FINAL_FROM:
        return None                         # FYERS may not have the start-of-day figure yet: ask again later
    fig = compute(db, user, cfg, cash, source)
    if fig is None:
        return None
    db.add(AccountDay(user_id=user.id, **{k: v for k, v in fig.items()}))
    try:
        db.commit()
    except Exception:
        db.rollback()                       # the other pod stored it first: use theirs
    return stored(db, user)


_RETRY_SECONDS = 60
_TAKE_FROM = '09:00'                        # the morning figure is taken from here on, on market days only
_TAKE_UNTIL = '15:45'                       # ...and not after the session (nothing can be traded then)
_ZERO_FINAL_FROM = '09:15'                  # a 0 cash read is kept only from the open (before, it may be early)


def _hhmm() -> str:
    from radar.utils import now_ist
    return now_ist().strftime('%H:%M')
_FAILED: dict = {}                          # user id -> monotonic time of the last failed FYERS read


def refresh_all(db: Session, cfg: dict) -> None:
    """Run at the start of every order-engine pass, before any user's entries: take today's figure for each
    live account that has none yet. Each account is committed on its own; a failure never touches another
    account, and a failed FYERS read is retried at most once a minute."""
    import time
    from radar.utils import is_market_day, now_ist
    if not is_market_day(now_ist().date()) or not (_TAKE_FROM <= _hhmm() < _TAKE_UNTIL):
        return                              # e.g. a practice sim ticking the engine at night: no live figure
    for u in db.query(User).filter(User.trading_mode == 'live').all():
        if getattr(u, 'sim_enabled', 0) or stored(db, u) is not None:
            continue
        if time.monotonic() - _FAILED.get(u.id, -1e9) < _RETRY_SECONDS:
            continue
        try:
            if refresh_user(db, u, cfg) is None:
                _FAILED[u.id] = time.monotonic()
            else:
                _FAILED.pop(u.id, None)
        except Exception as e:
            db.rollback()
            _FAILED[u.id] = time.monotonic()
            print(f'[capital] refresh skipped for user {u.id}: {type(e).__name__}')


def snapshot(db: Session, user: User, cfg: dict) -> dict | None:
    """Today's figures for the account, READ ONLY (no broker call, no write). Paper is computed on the spot;
    live comes from the stored morning figure, None until it has been taken."""
    if getattr(user, 'sim_enabled', 0):
        return None
    if account_mode(user) == 'paper':
        return compute(db, user, cfg, None, 'paper capital setting')
    return stored(db, user)


def intraday_capital(db: Session, user: User, cfg: dict, *, for_loss_limit: bool = False):
    """The intraday slice for today. Live with no figure yet (no login, FYERS unreadable): None for entries -
    no new trades. For the daily loss limit it never goes missing: the latest figure on record, else the paper
    capital setting, so the limit keeps protecting open positions."""
    snap = snapshot(db, user, cfg) if not getattr(user, 'sim_enabled', 0) else None
    if getattr(user, 'sim_enabled', 0):
        return _paper_capital(user, cfg)
    if snap is not None and (snap['intraday'] or not for_loss_limit):
        return float(snap['intraday'])
    if not for_loss_limit:
        return None
    # The loss limit must never switch off (a 0 base disables it): positions can be open with no figure or a
    # 0 slice (opened before today's figure, e.g. across a deploy). Use the last non-zero intraday figure on
    # record, else today's account total, else the paper setting.
    last = (db.query(AccountDay).filter(AccountDay.user_id == user.id, AccountDay.mode == account_mode(user),
                                        AccountDay.intraday > 0)
            .order_by(AccountDay.day.desc()).first())
    if last is not None:
        return float(last.intraday)
    if snap is not None and snap.get('total'):
        return float(snap['total'])
    return _paper_capital(user, cfg)
