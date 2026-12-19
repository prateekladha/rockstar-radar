"""Per-user signal alerts — the dispatcher behind the Alerts page.

This lives in the server rather than the scanner for two reasons: the rules are per user, while a
single scanner can feed a whole household; and the scanner subprocess has no database. It is driven
by the scheduler, NOT by the browser polling /api/radar — the whole point is that a setup fires on
your phone with the dashboard closed.

Every send is recorded in AlertDelivery, which doubles as the dedup key: the sweep re-reads the same
radar state every few seconds, and a symbol sits in RETEST_READY for many minutes.
"""
from __future__ import annotations
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from radar.notify import format_ticket, send_telegram
from radar.utils import load_config, now_ist

from .crypto import decrypt
from .models import AlertConfig, AlertDelivery, Order, User

DEFAULT_STATES = ['CONFIRMED', 'RETEST_READY']
# What a stock's row says after a RETEST READY alert stopped being true, and what to tell the user.
_STAND_DOWN = {
    'CONFIRMED': 'The official candle did not confirm the retest. Still watching for a real one.',
    'FAILED': 'The retest failed — price closed back inside the opening range. Stand down.',
    'RETRACTED': 'The breakout did not hold. Stand down.',
    'RISK_FAIL': 'On the official candle the reward no longer justifies the risk. Stand down.',
    'EXPIRED': 'The entry is no longer clean (price moved away, or the window passed). Stand down.',
}
# A signal only alerts while it is FRESH. RETEST_READY already ages out of the radar (-> SIGNAL_AGED
# after 5 min), but CONFIRMED can sit in `all` for hours — without this gate, the first sweep after a
# user enables alerts mid-session (empty dedup) would blast a Telegram for every already-confirmed
# symbol at once. A confirmation fires at its bar close, so anything within the last few minutes is a
# genuinely current entry; older than this is backlog and is skipped (but still never re-alerted).
try:
    _FRESH_SEC = int(load_config().get('alert_fresh_seconds', 360) or 360)
except Exception:
    _FRESH_SEC = 360


# A standing RETEST READY can be invalidated by a LATER bar (price ran away from the entry, or closed back
# through the stop) hours after it was alerted. That stand-down is only worth a message while it can still
# matter: within this many minutes of the alert, or while a semi ticket for the signal awaits the user's
# Confirm. Later ones are recorded (and the alert retired) without a message.
_LATE_INVALIDATION_MIN = 60


def _semi_ticket_awaiting(db: Session, user: User, symbol: str, side: str) -> bool:
    """A semi-auto ticket for this stock and side still waiting for the user's Confirm."""
    from .watchpins import bare
    want = bare(symbol)
    return any(bare(o.symbol) == want for o in
               db.query(Order).filter_by(user_id=user.id, status='awaiting', side=side).all())


def _num(v):
    try:
        return float(v) if v is not None and v != '' else None
    except (TypeError, ValueError):
        return None


def _in_quiet_hours(cfg: AlertConfig, now) -> bool:
    """Quiet windows may wrap past midnight (e.g. 22:00 -> 07:00), so a plain range test is wrong."""
    start, end = (cfg.quiet_from or '').strip(), (cfg.quiet_to or '').strip()
    if not start or not end:
        return False
    hhmm = now.strftime('%H:%M')
    return (start <= hhmm < end) if start <= end else (hhmm >= start or hhmm < end)


def _config_for(user: User) -> dict:
    """Radar config with the user's own capital/risk, so the ticket's suggested quantity and rupee
    risk match what they see in the app rather than the server defaults."""
    cfg = dict(load_config())
    data = (user.settings.data if user.settings else None) or {}
    for key in ('capital_inr', 'risk_pct'):
        if data.get(key) is not None:
            cfg[key] = data[key]
    # Size the suggestion from the same intraday capital orders are sized from (server/capital.py).
    try:
        from sqlalchemy.orm import object_session
        from radar.control import user_settings
        from . import capital
        from .order_engine import _effective_capital
        sess = object_session(user)
        if sess is None and capital.account_mode(user) == 'live':
            cfg['capital_inr'] = 0.0             # live, figure unreadable here: suggest no size, never the paper one
        if sess is not None:
            intraday = capital.intraday_capital(sess, user, cfg)
            # Live with no figure yet (or a 0 slice): no size is suggested rather than one from the paper setting.
            cfg['capital_inr'] = (_effective_capital(sess, user, float(intraday),
                                                     user_settings(data), cfg) if intraday else 0.0)
    except Exception:
        pass
    return cfg


def _ticket(row: dict, when) -> SimpleNamespace:
    """Shape a radar row like a Signal so the live scanner's formatter can render it — one message
    format for every path, so a phone alert never disagrees with the dashboard."""
    return SimpleNamespace(
        symbol=row.get('symbol') or '', side=row.get('side') or '', state=row.get('state') or '',
        time=when.strftime('%Y-%m-%d %H:%M:%S'), score=row.get('score') or 0,
        entry=_num(row.get('entry')), stop=_num(row.get('stop')), target=_num(row.get('target')),
        net_rr=_num(row.get('net_rr')), provisional=bool(row.get('provisional')))


def _format_smc_alert(opp: dict, simulated: bool = False) -> str:
    """Format SMC opportunity as a Telegram message."""
    symbol = opp.get('symbol', '').replace('NSE:', '').replace('-EQ', '')
    score = opp.get('score', 0)
    price = opp.get('price', 0)
    zone = opp.get('zone', 'EQUILIBRIUM')
    note = opp.get('note', '')

    # Zone emoji
    zone_emoji = '🔴' if zone == 'PREMIUM' else '🟢' if zone == 'DISCOUNT' else '🟡'

    # Structure info
    structure = opp.get('recent_structure', '')
    structure_text = f"\n📊 <b>Structure:</b> {structure}" if structure else ''

    # Key levels
    levels = []
    if opp.get('strong_high'):
        levels.append(f"Strong High: {opp['strong_high']:.2f}")
    if opp.get('strong_low'):
        levels.append(f"Strong Low: {opp['strong_low']:.2f}")
    if opp.get('weak_high'):
        levels.append(f"Weak High: {opp['weak_high']:.2f}")
    if opp.get('weak_low'):
        levels.append(f"Weak Low: {opp['weak_low']:.2f}")
    levels_text = '\n📍 <b>Levels:</b> ' + ', '.join(levels) if levels else ''

    # Order blocks / FVG
    ob_count = (opp.get('bullish_order_blocks', 0) or 0) + (opp.get('bearish_order_blocks', 0) or 0)
    ob_text = f"\n📦 <b>Order Blocks:</b> {ob_count} detected" if ob_count > 0 else ''

    banner = '🧪 <b>PRACTICE MODE</b> — ' if simulated else ''

    msg = (f"{banner}<b>SMC OPPORTUNITY ALERT</b>\n\n"
           f"📈 <b>{symbol}</b>\n"
           f"💰 <b>Price:</b> ₹{price:.2f}\n"
           f"{zone_emoji} <b>Zone:</b> {zone}\n"
           f"⭐ <b>Score:</b> {score}/100"
           f"{structure_text}"
           f"{levels_text}"
           f"{ob_text}\n")

    if note:
        msg += f"\n💡 {note}\n"

    msg += f"\n🕐 {now_ist().strftime('%d %b %Y, %I:%M %p')} IST"

    return msg


def _sent_at_ist(d):
    """When a delivery was recorded, as an aware IST time (the column is naive UTC)."""
    from datetime import timezone
    return d.sent_at.replace(tzinfo=timezone.utc).astimezone(now_ist().tzinfo) if d.sent_at else None


def _changed_at(row: dict):
    """Wall-clock time of a radar row's last state change (aware), or None if the feed does not say."""
    from datetime import datetime
    try:
        v = datetime.fromisoformat(row.get('state_changed_at') or '')
    except (TypeError, ValueError):
        return None
    return v if v.tzinfo else None


def _retire(db: Session, d) -> bool:
    """Retire a RETEST_READY delivery by renaming it (history kept, key freed). The conditional UPDATE is
    the claim: of two sweeps racing on one record only one changes a row. The suffix is the record's own
    id, so the new name can never collide with another."""
    try:
        n = (db.query(AlertDelivery).filter(AlertDelivery.id == d.id, AlertDelivery.state == 'RETEST_READY')
             .update({'state': f'RETEST_READY@{d.id}'}, synchronize_session=False))
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return n == 1


def dispatch(db: Session, user: User, state: dict) -> int:
    """Send alerts for any newly-reached state in this user's radar. Returns messages sent."""
    cfg = db.query(AlertConfig).filter_by(user_id=user.id).first()
    if cfg is None or not cfg.enabled:
        return 0
    if not (cfg.channels or {}).get('telegram', True):
        return 0
    token, chat = decrypt(cfg.telegram_token_enc), (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return 0
    now = now_ist()
    if _in_quiet_hours(cfg, now):
        return 0

    wanted = set(cfg.states or DEFAULT_STATES)
    floor = int(cfg.min_score or 0)
    day = now.date().isoformat()
    simulated = bool(user.sim_enabled)
    conf = _config_for(user)
    already = {(d.symbol, d.side, d.state) for d in
               db.query(AlertDelivery).filter_by(user_id=user.id, day=day).all()}

    sent = 0

    # === ORB ALERTS ===
    for row in (state.get('all') or []):
        st = row.get('state')
        if st not in wanted or (row.get('score') or 0) < floor:
            continue
        # Freshness gate: only alert a currently-fresh signal. A CONFIRMED that has sat for hours
        # (age unknown/too old) is backlog — skip it (never claimed, so never sent, and no spam when
        # alerts are enabled mid-session). Fresh signals are caught within one 20s sweep of appearing.
        age = row.get('signal_age_sec')
        if age is None or age > _FRESH_SEC:
            continue
        key = (row.get('symbol'), row.get('side'), st)
        if not key[0]:
            continue
        if key in already and st == 'RETEST_READY':
            # Already alerted today - unless THIS retest became ready after that alert went out: the
            # earlier one was withdrawn and a real one took its place between two sweeps. Retire the old
            # record and announce the new signal.
            prev = (db.query(AlertDelivery)
                    .filter_by(user_id=user.id, day=day, symbol=key[0], side=key[1], state=st).first())
            sent_at, changed = (_sent_at_ist(prev) if prev is not None else None), _changed_at(row)
            if sent_at and changed and changed > sent_at + timedelta(seconds=1) and _retire(db, prev):
                already.discard(key)
        if key in already:
            continue
        # Claim the key BEFORE sending. If the send hangs or the process dies mid-flight we would
        # far rather lose one alert than re-announce the same setup on every sweep.
        row_rec = AlertDelivery(user_id=user.id, day=day, symbol=key[0], side=key[1], state=st)
        db.add(row_rec)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()          # another sweep already claimed it
            already.add(key)
            continue
        already.add(key)
        res = send_telegram(format_ticket(_ticket(row, now), conf, simulated=simulated),
                            token=token, chat_id=chat)
        row_rec.ok = 1 if res.get('ok') else 0
        row_rec.detail = (res.get('message') or '')[:300]
        db.commit()
        if res.get('ok'):
            sent += 1

    # === STAND-DOWN ===
    # A RETEST READY alert that was sent and has since stopped being true FOR THAT SAME SETUP: tell the
    # user, and retire the delivery so a real retest later the same day is announced. "Same setup" matters:
    # the row can also come from a different feed (own scanner / household scanner / practice) or a reset.
    #   - the row must have CHANGED after the alert went out (wall clock, `state_changed_at`: a late
    #     official candle stamps its event with the bar's time, which can be hours before the alert);
    #   - same side; and back-to-CONFIRMED only counts when the engine says it withdrew a retest.
    rows_by_symbol = {r.get('symbol'): r for r in (state.get('all') or []) if r.get('symbol')}
    for d in db.query(AlertDelivery).filter_by(user_id=user.id, day=day, state='RETEST_READY').all():
        row = rows_by_symbol.get(d.symbol) or {}
        now_state = row.get('underlying_state') or row.get('state')
        if now_state not in _STAND_DOWN or row.get('side') != d.side:
            continue
        if now_state == 'CONFIRMED' and not row.get('retest_withdrawn'):
            continue
        alerted_at, changed = _sent_at_ist(d), _changed_at(row)
        if not (alerted_at and changed and changed > alerted_at - timedelta(seconds=2)):
            continue                     # that row's last change predates the alert: not this setup
        was_sent = bool(d.ok)
        late = (bool(row.get('retest_invalidated'))
                and changed - alerted_at > timedelta(minutes=_LATE_INVALIDATION_MIN)
                and not _semi_ticket_awaiting(db, user, d.symbol, d.side))
        if not _retire(db, d):
            continue                     # another sweep got there first
        if not was_sent:
            continue
        note = AlertDelivery(user_id=user.id, day=day, symbol=d.symbol, side=d.side, state=f'STAND_DOWN@{d.id}')
        db.add(note)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        if late:
            # invalidated long after the alert, no ticket waiting on it: recorded, not sent
            note.ok = 0
            note.detail = (f'not sent: invalidated ({now_state}) '
                           f'{int((changed - alerted_at).total_seconds() // 60)} min after the alert')[:300]
            db.commit()
            continue
        bare = (d.symbol or '').replace('NSE:', '').replace('-EQ', '')
        banner = '🧪 <b>PRACTICE MODE</b> — ' if simulated else ''
        res = send_telegram(f"{banner}↩️ <b>{bare}</b> {d.side} — RETEST READY withdrawn\n{_STAND_DOWN[now_state]}\n"
                            '<i>This is about new entries only; an open position keeps its own stop.</i>',
                            token=token, chat_id=chat)
        note.ok = 1 if res.get('ok') else 0
        note.detail = (res.get('message') or '')[:300]
        db.commit()
        if res.get('ok'):
            sent += 1

    # === SMC ALERTS ===
    if cfg.smc_alerts_enabled:
        smc_floor = int(cfg.smc_min_score or 70)
        smc_already = {d.symbol for d in
                       db.query(AlertDelivery).filter_by(
                           user_id=user.id, day=day, state='SMC', side='').all()}

        for opp in (state.get('smc_opportunities') or []):
            score = opp.get('score', 0)
            if score < smc_floor:
                continue

            symbol = opp.get('symbol', '')
            if not symbol or symbol in smc_already:
                continue

            # Claim the key
            row_rec = AlertDelivery(user_id=user.id, day=day, symbol=symbol, side='', state='SMC')
            db.add(row_rec)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                smc_already.add(symbol)
                continue
            smc_already.add(symbol)

            res = send_telegram(_format_smc_alert(opp, simulated=simulated),
                                token=token, chat_id=chat)
            row_rec.ok = 1 if res.get('ok') else 0
            row_rec.detail = (res.get('message') or '')[:300]
            db.commit()
            if res.get('ok'):
                sent += 1

    return sent


def sample_message(user: User) -> str:
    """Exactly what a real alert looks like, for the Test button.

    A test that just says "connected" proves the chat id resolves and nothing else. This renders
    the real ticket through the real formatter with this user's own capital and risk, so what
    arrives now is character-for-character what arrives on a Monday morning.
    """
    row = {'symbol': 'NSE:BHARTIARTL-EQ', 'side': 'LONG', 'state': 'RETEST_READY', 'score': 86,
           'entry': 2094.0, 'stop': 2071.80, 'target': 2140.0, 'net_rr': 2.31}
    # No practice banner even in simulation: the test banner already says this isn't real, and
    # stacking two makes the ticket itself harder to read — which is the thing being shown.
    body = format_ticket(_ticket(row, now_ist()), _config_for(user))
    return ('🧪 <b>TEST ALERT</b> — sample data. No such setup exists right now.\n'
            'A real one arrives the moment a stock reaches this state.\n\n' + body)


def sweep(db: Session) -> int:
    """Every user with alerts on, against whatever scanner is already feeding their radar.

    Uses effective_cc, which never starts a scanner: a background notifier must not spin up a
    broker session or spend quota on behalf of someone who isn't even using the app.
    """
    from . import scanners
    import urllib.request
    import json as jsonlib

    users = (db.query(User).join(AlertConfig, AlertConfig.user_id == User.id)
             .filter(AlertConfig.enabled == 1).all())
    total = 0
    for user in users:
        try:
            # Health-aware feed selection (mirrors the radar display): the user's OWN scanner if its
            # websocket is actually live, else the household's shared feed. This is the fix for a
            # degraded own-feed (stuck-reconnecting WS with an ok=true health file) silently killing
            # the user's alerts — alerts now ride the household's healthy feed, just like the display.
            cc, state = scanners.effective_feed(db, user)
            if cc is None or state is None or state.get('offline'):
                continue

            # Fetch SMC opportunities if SMC alerts are enabled
            cfg = db.query(AlertConfig).filter_by(user_id=user.id).first()
            if cfg and cfg.smc_alerts_enabled:
                try:
                    with urllib.request.urlopen(
                        f'http://127.0.0.1:{cc.scanner_port}/api/smc-state', timeout=3) as resp:
                        smc_data = jsonlib.loads(resp.read())
                        state['smc_opportunities'] = smc_data.get('opportunities', [])
                except Exception as e:
                    print(f'[alerts] failed to fetch SMC state for user {user.id}: {e}')
                    state['smc_opportunities'] = []

            total += dispatch(db, user, state)
        except Exception as e:     # one user's failure must never stop the others
            db.rollback()
            print(f'[alerts] sweep failed for user {user.id}: {type(e).__name__}: {e}')
    return total
