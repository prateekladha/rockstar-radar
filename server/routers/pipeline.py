"""P3 observability: is the whole pipeline working right now, and what happened to one stock today.

  GET /api/pipeline-health      one line per stage (broker login -> market feed -> opening ranges -> order
                                engine -> auto-trade decisions), each ok / warn / bad with a plain sentence;
  GET /api/stock-day/{symbol}   everything the platform decided about one stock today: its radar row and
                                why it is in that state, the auto-trader's verdicts, and the orders it placed.

Both are read-only and make no broker calls (the broker stage reads the cached circuit state only).
"""
from __future__ import annotations

import collections
from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import require_user
from ..db import get_db
from ..models import AutoVerdict, EngineLease, Order, User
from ..watchpins import bare as _bare

router = APIRouter(tags=['pipeline'])

_MARKET_OPEN, _MARKET_CLOSE = '09:15', '15:30'


def _item(key: str, label: str, status: str, text: str, **extra) -> dict:
    return {'key': key, 'label': label, 'status': status, 'text': text, **extra}


def _ist_now():
    from radar.utils import now_ist
    return now_ist()


def _today_utc_bounds(now):
    """Today's IST day as naive-UTC bounds (Order.created_at is stored naive UTC)."""
    from datetime import timedelta, timezone
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    lo = start.astimezone(timezone.utc).replace(tzinfo=None)
    return lo, lo + timedelta(days=1)


def _broker_item(db: Session, user: User) -> dict:
    from .. import scanners
    try:
        own = scanners._own_broker(db, user)
    except Exception:
        own = None
    if own is None:
        return _item('broker', 'Broker login', 'warn', 'No broker account connected; the shared feed is used.')
    fresh = False
    try:
        fresh = bool(own.token_enc) and scanners._token_is_fresh_today(own)
    except Exception:
        pass
    if not fresh:
        return _item('broker', 'Broker login', 'bad', "Today's FYERS login is missing: no live orders and no margin "
                                                      'checks until you log in.')
    try:
        from ..broker_orders import broker_health
        h = broker_health(own.app_id) or {}
    except Exception:
        h = {}
    if h.get('state') == 'open':
        return _item('broker', 'Broker login', 'warn', 'Logged in, but FYERS calls from this server are paused after '
                                                       'repeated errors (they resume on their own).')
    return _item('broker', 'Broker login', 'ok', "Logged in to FYERS for today.")


def _feed_items(state: dict, market_open: bool) -> list:
    mode = state.get('data_mode')
    if mode != 'live' or state.get('stalled'):
        why = state.get('reason') or state.get('message') or 'The scanner is not running.'
        st = 'bad' if market_open else 'warn'
        return [_item('feed', 'Market feed', st, why), _item('ranges', 'Opening ranges', st, 'Waiting for the feed.')]
    rows = state.get('all') or []
    monitored = state.get('monitored') or len(rows)
    ticking = state.get('received_ticks') or 0
    anchors = state.get('anchors_ready') or 0
    feed_ok = monitored and ticking >= 0.9 * monitored
    feed = _item('feed', 'Market feed', 'ok' if feed_ok or not market_open else 'warn',
                 f'{ticking} of {monitored} stocks have live prices.', monitored=monitored, ticking=ticking)
    now = _ist_now().strftime('%H:%M')
    if now < '09:30':
        ranges = _item('ranges', 'Opening ranges', 'ok', f'Forming until 09:30 ({anchors} of {monitored} ready).')
    else:
        rng_ok = monitored and anchors >= 0.95 * monitored
        ranges = _item('ranges', 'Opening ranges', 'ok' if rng_ok else ('bad' if anchors == 0 else 'warn'),
                       f'{anchors} of {monitored} stocks have their opening range.'
                       + ('' if rng_ok else ' Stocks without one cannot signal.'), ready=anchors)
    return [feed, ranges]


def _engine_item(db: Session, market_open: bool) -> dict:
    row = db.get(EngineLease, 'order-engine')
    now = datetime.utcnow()
    if row is not None and row.expires_at and row.expires_at > now:
        who = (row.holder or '').split(':')[0]
        pod = 'its own pod' if who.startswith('order-engine') else 'the scanner pod'
        return _item('engine', 'Order engine', 'ok', f'Running on {pod}: managing entries, stops, targets and square-off.')
    if market_open:
        return _item('engine', 'Order engine', 'bad', 'No order engine is running: open positions are not being '
                                                      'managed. Check the order-engine pod.')
    return _item('engine', 'Order engine', 'ok', 'Idle outside market hours (it starts at 09:00).')


def _decisions_item(db: Session, user: User, day: str) -> dict:
    rows = db.query(AutoVerdict).filter_by(user_id=user.id, day=day).all()
    by = collections.Counter(v.code for v in rows)
    placed = by.get('placed', 0) + by.get('awaiting', 0)
    top = ', '.join(f'{_CODE_TEXT.get(c, c)} {n}' for c, n in by.most_common(3) if c not in ('placed', 'awaiting'))
    text = (f'{len(rows)} setups judged today, {placed} traded.' + (f' Most common reasons not to trade: {top}.' if top else '')
            if rows else 'No setup has reached the auto-trader yet today.')
    return _item('decisions', 'Auto-trade decisions', 'ok', text, counts=dict(by))


_CODE_TEXT = {'reward_risk': 'reward-to-risk too low', 'no_structure_break': 'no structure break',
              'too_old': 'signal too old', 'margin': 'not enough capital', 'account': 'position or loss limit',
              'not_in_list': 'outside the auto-trade list', 'manual': 'strategy set to manual',
              'no_broker': 'broker login missing', 'entry_hours': 'outside entry hours', 'size': 'risk too small',
              'in_position': 'already in the stock', 'stopped_today': 'stopped out earlier',
              'max_trades': 'trade limit for the stock', 'pending': 'order already waiting',
              'not_placed': 'order refused', 'manual_position': 'manual position held'}


@router.get('/api/pipeline-health')
def pipeline_health(user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import scanners
    now = _ist_now()
    hhmm = now.strftime('%H:%M')
    try:
        from radar.utils import is_market_day
        trading_day = bool(is_market_day(now.date()))
    except Exception:
        trading_day = now.weekday() < 5
    market_open = trading_day and _MARKET_OPEN <= hhmm < _MARKET_CLOSE
    try:
        state = scanners.radar_state(db, user) or {}
    except Exception as e:
        state = {'data_mode': 'error', 'reason': f'Could not read the scanner ({type(e).__name__}).'}
    items = [_broker_item(db, user), *_feed_items(state, market_open), _engine_item(db, market_open)]
    try:
        items.append(_decisions_item(db, user, now.date().isoformat()))
    except Exception:
        items.append(_item('decisions', 'Auto-trade decisions', 'warn', 'Could not read today\'s decisions.'))
    worst = 'bad' if any(i['status'] == 'bad' for i in items) else 'warn' if any(i['status'] == 'warn' for i in items) else 'ok'
    return {'at': now.strftime('%H:%M:%S'), 'market_open': market_open, 'status': worst, 'items': items}


@router.get('/api/stock-day/{symbol}')
def stock_day(symbol: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import scanners
    now = _ist_now()
    day = now.date().isoformat()
    sym = _bare(symbol)
    verdicts = [{'strategy': v.strategy.upper(), 'side': v.side, 'code': v.code, 'reason': v.reason,
                 'at': v.updated_at.isoformat() if v.updated_at else None}
                for v in db.query(AutoVerdict).filter_by(user_id=user.id, day=day, symbol=sym).all()]
    lo, hi = _today_utc_bounds(now)
    orders = [o.public() for o in db.query(Order).filter(Order.user_id == user.id, Order.created_at >= lo,
                                                          Order.created_at < hi).all()
              if _bare(o.symbol) == sym]
    row = None
    try:
        for r in (scanners.radar_state(db, user) or {}).get('all') or []:
            if _bare(r.get('symbol') or '') == sym:
                row = {k: r.get(k) for k in ('state', 'side', 'price', 'orh', 'orl', 'entry', 'stop', 'target', 'net_rr',
                                             'rvol', 'reason', 'decision', 'state_changed_at', 'signal_age_sec')}
                break
    except Exception:
        row = None
    return {'symbol': sym, 'day': day, 'radar': row, 'verdicts': verdicts, 'orders': orders}
