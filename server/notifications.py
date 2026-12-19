"""Telegram notifications — owner alerts (signups, daily P&L) and per-user reconnect reminders.

All sends are best-effort via the support bot token (SUPPORT_TELEGRAM_BOT_TOKEN). If the creds aren't
configured yet, every function is a quiet no-op — nothing breaks.
"""
from __future__ import annotations
import os
from datetime import timezone

from sqlalchemy.orm import Session

from radar.notify import send_telegram
from radar.utils import IST, now_ist

from .models import BrokerConnection, Order, User


def _support_token() -> str:
    """The owner/support bot token. Accepts either an ENCRYPTED value (Fernet, same scheme as the
    per-user alert tokens — so the raw token never sits in plaintext in the vault) or a plaintext
    token. Decryption is attempted first; a non-ciphertext value is used as-is."""
    raw = os.environ.get('SUPPORT_TELEGRAM_BOT_TOKEN', '').strip()
    if not raw:
        return ''
    from .crypto import decrypt
    return (decrypt(raw) or raw).strip()


def _support_chat() -> str:
    return os.environ.get('SUPPORT_TELEGRAM_CHAT_ID', '').strip()


def _site() -> str:
    return (os.environ.get('PUBLIC_BASE_URL') or 'https://intraday.live').rstrip('/')


def notify_new_signup(user: User) -> None:
    token, chat = _support_token(), _support_chat()
    if not (token and chat):
        return
    text = (f'🎉 <b>New signup</b> · Rockstar Radar\n'
            f'<b>{user.display_name}</b> ({user.email})\n'
            f'{now_ist().strftime("%d %b %Y, %H:%M")} IST')
    try:
        send_telegram(text, token=token, chat_id=chat)
    except Exception as e:
        print(f'signup notify failed: {e}')


def _is_today_ist(dt) -> bool:
    if not dt:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).date() == now_ist().date()


def _fyers_today(db: Session, user) -> dict | None:
    """FYERS's own figure for a LIVE user's intraday equity trades today (owner's rule: in live, the P&L is FYERS's,
    not the sum of the platform's rows - that misses trades placed in the FYERS app and counted paper rows too).
    One positions read (or the copy read in the last two minutes); the stored day row when that is not possible.
    None for paper / practice users, or when FYERS could NOT be read. A read that succeeded but listed no intraday
    equity position (and no stored figure for the day) is a real answer - FYERS says flat - returned as gross 0.0,
    stocks 0, `flat` True: it is not "not read"."""
    if (getattr(user, 'trading_mode', None) or 'paper') != 'live' or getattr(user, 'sim_enabled', 0):
        return None
    read_ok = False
    try:
        from . import scanners
        from .broker_orders import broker_pnl_snapshot
        from .crypto import decrypt
        own = scanners._own_broker(db, user)
        if own is not None and own.token_enc and scanners._token_is_fresh_today(own):
            snap = broker_pnl_snapshot(own.app_id, decrypt(own.token_enc) or '') or {}
            read_ok = True            # broker_pnl_snapshot raises when the read fails
            per = snap.get('eq_per_symbol') or {}
            if per:
                re_, un = float(snap.get('eq_realized') or 0.0), float(snap.get('eq_unrealized') or 0.0)
                return {'gross': round(re_ + un, 2), 'realized': round(re_, 2), 'unrealized': round(un, 2),
                        'stocks': len(per), 'open': sum(1 for v in per.values() if int(v.get('net_qty') or 0))}
    except Exception as e:
        print(f'daily P&L: FYERS positions not read for user {getattr(user, "id", "?")}: {type(e).__name__}')
        try:
            db.rollback()          # a failed read must not leave the session unusable for the next user
        except Exception:
            pass
    try:
        from . import fyers_pnl
        row = fyers_pnl.today_row(db, user)
        if row and row.get('gross') is not None:
            return {'gross': round(float(row['gross']), 2), 'realized': None, 'unrealized': None,
                    'stocks': None, 'open': 0}
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    if read_ok:
        return {'gross': 0.0, 'realized': 0.0, 'unrealized': 0.0, 'stocks': 0, 'open': 0, 'flat': True}
    return None


def _today_pnl(db: Session, user) -> tuple[float, int, int]:
    """(realised P&L today, #closed today, #still open) of the PLATFORM's rows for a user, in the user's own
    context only: live rows for a live user, paper rows for a paper user, practice rows in practice - never mixed.
    Shared by the owner summary and the per-user DM so both report the same number."""
    mode = 'live' if (getattr(user, 'trading_mode', None) or 'paper') == 'live' else 'paper'
    q = db.query(Order).filter(Order.user_id == user.id)
    if getattr(user, 'sim_enabled', 0):
        q = q.filter(Order.sim == 1)
    else:
        q = q.filter(Order.sim == 0, Order.mode == mode)
    rows = q.filter(Order.status.in_(('closed', 'open'))).all()
    today = [o for o in rows if o.status == 'closed' and _is_today_ist(o.closed_at)]
    return sum((o.pnl or 0) for o in today), len(today), sum(1 for o in rows if o.status == 'open')


def notify_daily_pnl(db: Session) -> bool | None:
    """End-of-session summary: each user's P&L for today, to the owner's support Telegram. A live user's figure is
    FYERS's own (all intraday trades, before charges); a paper user's is the platform's paper trades. The two are
    different money (real rupees vs paper rupees) so each has its OWN total - they are never added together.
    Returns False when the message could not be sent (the scheduler tries again), None when no support bot is set."""
    token, chat = _support_token(), _support_chat()
    if not (token and chat):
        return None
    live, paper, practice = [], [], []
    live_total = paper_total = practice_total = 0.0
    not_read = live_read = 0
    for u in db.query(User).all():
        day_pnl, n, _open = _today_pnl(db, u)
        trades = f'{n} trade{"s" if n != 1 else ""}'
        if getattr(u, 'sim_enabled', 0):
            if n:
                practice_total += day_pnl
                practice.append(f'• {u.display_name}: ₹{round(day_pnl):,} ({trades})')
            continue
        if (getattr(u, 'trading_mode', None) or 'paper') == 'live':
            fy = _fyers_today(db, u)
            if fy is not None and fy.get('flat') and n == 0:
                continue                      # FYERS read: flat, and no platform trade - an idle day, not listed
            if fy is not None:
                live_read += 1
                live_total += fy['gross']
                live.append(f'• {u.display_name}: ₹{round(fy["gross"]):,} (FYERS, before charges; '
                            f'of which platform trades ₹{round(day_pnl):,}, {n})')
            else:
                # FYERS could not be read: the platform's rows miss anything traded by hand in the FYERS app, so
                # the line says so and stays OUT of the FYERS total. Always COUNTED (the summary says how many were
                # not read); listed only when there are platform trades to show.
                not_read += 1
                if n == 0:
                    continue
                live.append(f'• {u.display_name}: ₹{round(day_pnl):,} (platform rows only — FYERS not read; {trades})')
            continue
        if n == 0:
            continue
        paper_total += day_pnl
        paper.append(f'• {u.display_name}: ₹{round(day_pnl):,} ({trades})')
    parts = []
    if live or not_read:
        parts.append('<b>Live (FYERS)</b>' + ''.join('\n' + x for x in live)
                     + (f'\n<b>Live total (FYERS, before charges): ₹{round(live_total):,}</b>' if live_read else '')
                     + (f'\n{not_read} live user{"s" if not_read != 1 else ""} not read from FYERS — not in this total'
                        if not_read else ''))
    if paper:
        parts.append('<b>Paper</b>\n' + '\n'.join(paper) + f'\n<b>Paper total: ₹{round(paper_total):,}</b>')
    if practice:
        parts.append('<b>Practice simulation</b>\n' + '\n'.join(practice)
                     + f'\n<b>Practice total: ₹{round(practice_total):,}</b>')
    if not parts:
        parts = ['No closed trades today.']
    text = f'📊 <b>Daily P&L</b> · {now_ist().strftime("%d %b %Y")}\n' + '\n\n'.join(parts)
    try:
        return bool((send_telegram(text, token=token, chat_id=chat) or {}).get('ok', True))
    except Exception as e:
        print(f'daily P&L notify failed: {e}')
        return False


def notify_user_daily_pnl(db: Session, skip=None, on_sent=None, failed: list | None = None) -> int:
    """End-of-session P&L to EACH user's OWN registered Telegram (their per-user alert bot —
    AlertConfig.telegram_token_enc + telegram_chat_id, the same creds that deliver signal alerts),
    not the shared owner/support bot. This is what the user actually wants on their phone and it does
    NOT depend on the support bot being provisioned. Sent only to users who have a bot configured AND
    had activity today (closed trades or an open position) — no 'nothing happened' spam. Returns the
    number of DMs sent.

    `skip`: user ids already sent today (not sent again); `on_sent(user_id)` is called after each delivered DM so
    the caller can remember it; `failed` collects the ids whose DM could not be prepared or delivered. One user's
    failure (rolled back) never stops the others."""
    from .models import AlertConfig
    sent = 0
    skip = skip or ()
    for uid in [u.id for u in db.query(User).all()]:
        if uid in skip:
            continue
        try:
            if _user_daily_dm(db, db.get(User, uid), AlertConfig):
                sent += 1
                if on_sent is not None:
                    on_sent(uid)
        except Exception as e:
            print(f'per-user daily P&L failed for user {uid}: {type(e).__name__}: {e}')
            if failed is not None:
                failed.append(uid)
            try:
                db.rollback()
            except Exception:
                pass
    return sent


def _user_daily_dm(db: Session, u, AlertConfig) -> bool:
    """One user's end-of-session DM. False when nothing is to be sent; raises when it could not be sent."""
    from .crypto import decrypt
    cfg = db.query(AlertConfig).filter_by(user_id=u.id).first()
    if cfg is None:
        return False
    token = decrypt(cfg.telegram_token_enc)
    chat = (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return False
    day_pnl, n, open_n = _today_pnl(db, u)
    fy = _fyers_today(db, u)
    if (fy is None or fy.get('flat')) and n == 0 and open_n == 0:
        return False   # flat day, nothing open — don't ping
    head = fy['gross'] if fy is not None else day_pnl
    sign = '🟢' if head >= 0 else '🔴'
    day = now_ist().strftime("%d %b %Y")
    if fy is not None:
        # LIVE: FYERS's account figure is THE number (it includes trades placed in the FYERS app).
        text = (f'{sign} <b>Your P&L today</b> · {day}\n'
                f'FYERS account: <b>₹{round(fy["gross"]):,}</b> before charges'
                + (f' · {fy["stocks"]} stock{"s" if fy["stocks"] != 1 else ""}' if fy.get('stocks') else '')
                + (f' · {fy["open"]} still open' if fy.get('open') else '')
                + f'\nof which platform trades: ₹{round(day_pnl):,} · {n} closed'
                + "\nFYERS's actual charges appear on the Trades page once its report is published.")
    else:
        live = (getattr(u, 'trading_mode', None) or 'paper') == 'live' and not getattr(u, 'sim_enabled', 0)
        text = (f'{sign} <b>Your P&L today</b> · {day}\n'
                + ('Platform trades only (FYERS figure not available): ' if live else 'Realised: ')
                + f'<b>₹{round(day_pnl):,}</b> · {n} closed trade{"s" if n != 1 else ""}'
                + (f' · {open_n} still open' if open_n else ''))
    r = send_telegram(text, token=token, chat_id=chat) or {}
    if not r.get('ok'):
        raise RuntimeError(f"Telegram did not accept the DM: {r.get('description') or r.get('message') or r}")
    return True


def notify_awaiting(db: Session, user: User, *, symbol: str, side: str, qty: int,
                            entry, stop, target, strategy: str) -> bool:
    """#1: Telegram support for SEMI-mode signals — when the engine prepares an order for the user to
    confirm, DM them the ticket + a tap-through link to the Trades page (where Confirm/Skip live), via
    their OWN alert bot (AlertConfig, same creds as signal alerts). Best-effort; quiet no-op if the user
    has no bot or has Telegram disabled. (In-chat tap-to-confirm needs a Telegram webhook — a follow-up.)"""
    from .crypto import decrypt
    from .models import AlertConfig
    cfg = db.query(AlertConfig).filter_by(user_id=user.id).first()
    if cfg is None or not (cfg.channels or {}).get('telegram', True):
        return False
    token = decrypt(cfg.telegram_token_enc)
    chat = (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return False
    text = (f'🟡 <b>Confirm needed</b> · {strategy}\n'
            f'<b>{side} {symbol}</b> × {qty}\n'
            f'Entry {entry} · Stop {stop} · Target {target if target else "let it run"}\n'
            f'👉 Review &amp; confirm: {_site()}/trades')
    # The DB read above is done in the caller's thread (SQLAlchemy sessions aren't thread-safe); the
    # network send is dispatched to a daemon thread so a slow Telegram API can NEVER stall the order
    # engine tick (this runs inside tick() in _place_auto_order).
    _dispatch_telegram(text, token, chat)
    return True


def swing_awaiting_text(n: int, fill_day: str, live: bool, mode: str = 'semi') -> str:
    """The Telegram text for a prepared rebalance: Semi asks for a Confirm before the day's cutoff; Manual ('advise')
    advice is placed or skipped by the owner and carries like the model's own orders."""
    kind = 'REAL delivery orders' if live else 'paper orders'
    if mode == 'advise':
        return (f'🟡 <b>Swing rebalance: advice ready</b>\n{n} {kind} are advised. Place or Skip them on the Swing page; '
                f'unplaced advice carries up to 5 sessions.\n👉 {_site()}/swing')
    return (f'🟡 <b>Swing rebalance: confirm needed</b>\n{n} {kind} are ready. Confirm or skip them '
            f'before 15:00 on {fill_day}, or they expire.\n👉 {_site()}/swing')


def notify_swing_awaiting(db: Session, user: User, *, n: int, fill_day: str, live: bool, mode: str = 'semi') -> bool:
    """Swing (semi): the monthly rebalance has prepared `n` delivery orders for the user to confirm on the
    Swing page before 15:00 on `fill_day`. Same per-user bot and toggle as notify_awaiting. Best-effort."""
    from .crypto import decrypt
    from .models import AlertConfig
    cfg = db.query(AlertConfig).filter_by(user_id=user.id).first()
    if cfg is None or not (cfg.channels or {}).get('telegram', True):
        return False
    token = decrypt(cfg.telegram_token_enc)
    chat = (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return False
    _dispatch_telegram(swing_awaiting_text(n, fill_day, live, mode), token, chat)
    return True


def notify_trade_alert(db: Session, user: User, text: str) -> bool:
    """Urgent live-trading alert (a stop could not be placed, an exit failed, square-off could not reach
    the broker) to the user's OWN Telegram bot. Sent regardless of the signal-alert channel toggle: these
    are about real money already at risk. Best-effort; False if the user has no bot."""
    from .crypto import decrypt
    from .models import AlertConfig
    cfg = db.query(AlertConfig).filter_by(user_id=user.id).first()
    if cfg is None:
        return False
    token = decrypt(cfg.telegram_token_enc)
    chat = (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return False
    _dispatch_telegram(f'🚨 <b>Live trading alert</b>\n{text}\n👉 {_site()}/trades', token, chat)
    return True


def _dispatch_telegram(text: str, token: str, chat: str) -> None:
    import threading

    def _go():
        try:
            send_telegram(text, token=token, chat_id=chat)
        except Exception as e:
            print(f'telegram send failed: {e}')
    threading.Thread(target=_go, name='tg-notify', daemon=True).start()


def remind_reconnect(db: Session, conns: list[BrokerConnection]) -> int:
    """DM each user whose broker needs today's login, with the link — via their OWN registered Telegram
    bot (the per-user alert bot: AlertConfig.telegram_token_enc + telegram_chat_id, the same creds that
    deliver their signal alerts), NOT the shared support bot (which isn't provisioned on OKE). A user
    with no per-user bot configured simply gets no reminder."""
    from .crypto import decrypt
    from .models import AlertConfig
    sent = 0
    for c in conns:
        u = c.user
        if not u:
            continue
        cfg = db.query(AlertConfig).filter_by(user_id=u.id).first()
        if cfg is None:
            continue
        token = decrypt(cfg.telegram_token_enc)
        chat = (cfg.telegram_chat_id or '').strip()
        if not token or not chat:
            continue
        text = (f'🔔 <b>Rockstar Radar</b> — log in to your broker for today before the market opens '
                f'so your scan runs.\n👉 {_site()}/brokers')
        try:
            if send_telegram(text, token=token, chat_id=chat).get('ok'):
                sent += 1
        except Exception as e:
            print(f'reconnect reminder failed for {u.email}: {e}')
    return sent
