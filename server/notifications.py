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


def notify_daily_pnl(db: Session) -> None:
    """End-of-session summary: each user's realised P&L for today, to the owner's support Telegram."""
    token, chat = _support_token(), _support_chat()
    if not (token and chat):
        return
    users = db.query(User).all()
    lines, total = [], 0.0
    for u in users:
        closed = (db.query(Order).filter_by(user_id=u.id, status='closed').all())
        day_pnl = sum((o.pnl or 0) for o in closed if _is_today_ist(o.closed_at))
        n = sum(1 for o in closed if _is_today_ist(o.closed_at))
        if n == 0:
            continue
        total += day_pnl
        lines.append(f'• {u.display_name}: ₹{round(day_pnl):,} ({n} trade{"s" if n != 1 else ""})')
    if not lines:
        lines = ['No closed trades today.']
    text = (f'📊 <b>Daily P&L</b> · {now_ist().strftime("%d %b %Y")}\n'
            + '\n'.join(lines)
            + f'\n<b>Total: ₹{round(total):,}</b>')
    try:
        send_telegram(text, token=token, chat_id=chat)
    except Exception as e:
        print(f'daily P&L notify failed: {e}')


def _today_pnl(db: Session, user_id: int) -> tuple[float, int, int]:
    """(realised P&L today, #closed today, #still open) for a user — shared by the owner summary and
    the per-user DM so both report the same number."""
    closed = db.query(Order).filter_by(user_id=user_id, status='closed').all()
    today = [o for o in closed if _is_today_ist(o.closed_at)]
    day_pnl = sum((o.pnl or 0) for o in today)
    open_n = db.query(Order).filter_by(user_id=user_id, status='open').count()
    return day_pnl, len(today), open_n


def notify_user_daily_pnl(db: Session) -> int:
    """End-of-session P&L to EACH user's OWN registered Telegram (their per-user alert bot —
    AlertConfig.telegram_token_enc + telegram_chat_id, the same creds that deliver signal alerts),
    not the shared owner/support bot. This is what the user actually wants on their phone and it does
    NOT depend on the support bot being provisioned. Sent only to users who have a bot configured AND
    had activity today (closed trades or an open position) — no 'nothing happened' spam. Returns the
    number of DMs sent."""
    from .crypto import decrypt
    from .models import AlertConfig
    sent = 0
    for u in db.query(User).all():
        cfg = db.query(AlertConfig).filter_by(user_id=u.id).first()
        if cfg is None:
            continue
        token = decrypt(cfg.telegram_token_enc)
        chat = (cfg.telegram_chat_id or '').strip()
        if not token or not chat:
            continue
        day_pnl, n, open_n = _today_pnl(db, u.id)
        if n == 0 and open_n == 0:
            continue   # flat day, nothing open — don't ping
        sign = '🟢' if day_pnl >= 0 else '🔴'
        text = (f'{sign} <b>Your P&L today</b> · {now_ist().strftime("%d %b %Y")}\n'
                f'Realised: <b>₹{round(day_pnl):,}</b> · {n} closed trade{"s" if n != 1 else ""}'
                + (f' · {open_n} still open' if open_n else ''))
        try:
            if send_telegram(text, token=token, chat_id=chat).get('ok'):
                sent += 1
        except Exception as e:
            print(f'per-user daily P&L failed for {u.email}: {e}')
    return sent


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


def notify_swing_awaiting(db: Session, user: User, *, n: int, fill_day: str, live: bool) -> bool:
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
    kind = 'REAL delivery orders' if live else 'paper orders'
    _dispatch_telegram(f'🟡 <b>Swing rebalance: confirm needed</b>\n{n} {kind} are ready. Confirm or skip them '
                       f'before 15:00 on {fill_day}, or they expire.\n👉 {_site()}/swing', token, chat)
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
