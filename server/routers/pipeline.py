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

from fastapi import APIRouter, Depends, Request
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


def _calendar_item(now) -> dict | None:
    """A warning while the official NSE holiday list for this year (or the year the next 7 days reach) is not
    loaded: on an unlisted holiday the platform would treat the day as a normal session."""
    from radar.utils import holiday_table_gap
    year = holiday_table_gap(now.date())
    if year is None:
        return None
    return _item('calendar', 'Holiday calendar', 'warn',
                 f'The official NSE holiday list for {year} is not loaded yet. On a market holiday the platform '
                 'would not know the market is shut. Load the list before trading on a doubtful day.', year=year)


_CODE_TEXT = {'reward_risk': 'reward-to-risk too low', 'no_structure_break': 'no structure break',
              'too_old': 'signal too old', 'margin': 'not enough capital', 'account': 'position or loss limit',
              'not_in_list': 'outside the auto-trade list', 'manual': 'strategy set to manual',
              'no_broker': 'broker login missing', 'entry_hours': 'outside entry hours', 'size': 'risk too small',
              'in_position': 'already in the stock', 'stopped_today': 'stopped out earlier',
              'max_trades': 'trade limit for the stock', 'pending': 'order already waiting',
              'not_placed': 'order refused', 'manual_position': 'manual position held',
              'too_large': 'order too large for the stock', 'margin_unreadable': 'margin not readable',
              'no_leverage': 'no intraday leverage', 'stale_price': 'price not current',
              'rule_d': 'rule D (VWAP side / first return)'}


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
    try:
        cal = _calendar_item(now)
        if cal:
            items.append(cal)
    except Exception:
        items.append(_item('calendar', 'Holiday calendar', 'warn', 'Could not check the holiday calendar.'))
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


# ---------------------------------------------------------------------------------------------------------------
# P3 per-stock drill-down: everything about one stock on one day, both strategies, in time order, with a plain
# answer to "why was there no trade?". Read-only; no broker calls. Today's engine view (radar row, ORB event trail,
# SMC score) comes from the running scanner; the decision trail from the engine-state snapshots on the scanner's
# volume (also for earlier days); verdicts and orders from the database.
# ---------------------------------------------------------------------------------------------------------------
_BLOCKED_TEXT = {
    'reward_risk': 'it retested, but the reward-to-risk after costs was below the minimum',
    'failed': 'the breakout failed (price closed back inside the opening range)',
    'expired': 'the retest did not come in time (the setup expired)',
    'retracted': 'the breakout was withdrawn when the official candle disagreed with the live one',
    'or_width': 'its opening range was outside the allowed width band',
    'rvol_below_watch': 'its relative volume never reached the watch level',
    'no_opening_range': 'it has no opening range yet (the official 09:15 candle has not been taken in)',
    'awaiting_breakout': 'no breakout of the opening range with enough volume yet',
}


def _valid_day(day: str) -> bool:
    """A real YYYY-MM-DD date (it ends up in a file path on the scanner volume)."""
    import re
    if not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        return False
    try:
        datetime.strptime(day, '%Y-%m-%d')
        return True
    except ValueError:
        return False


def _hhmm(ts) -> str:
    s = str(ts or '')
    return s[11:16] if len(s) >= 16 else s[:5]


def why_no_trade(orb: dict | None, smc_opp: dict | None, smc_dbg: dict | None, verdicts: list,
                 orders: list, threshold: int = 35) -> list:
    """Plain sentences: what each strategy concluded about the stock and, when nothing was traded, why. Pure."""
    out = []
    if orders:
        out.append(f'{len(orders)} order(s) today - see below.')
    by = {v['strategy']: v for v in verdicts}
    # ORB
    if orb is None:
        out.append('ORB: the scanner has no row for this stock today (not in today\'s scan, or the scanner is off).')
    else:
        st = orb.get('state') or '?'
        d = orb.get('decision') or {}
        blocked = d.get('blocked_by')
        if st == 'RETEST_READY' and not blocked:
            line = 'ORB: a tradeable retest' + (f" at {orb.get('entry')}" if orb.get('entry') else '') + '.'
        elif st == 'CONFIRMED' and blocked in (None, 'awaiting_breakout'):
            # the engine's blocking gate reads "awaiting_breakout" until a retest; for a confirmed breakout
            # that would be wrong - the breakout is done, the trade is the retest
            line = 'ORB: breakout confirmed - waiting for its retest (the retest is the trade).'
        else:
            line = f'ORB: {st.replace("_", " ").lower()} - ' + _BLOCKED_TEXT.get(blocked, orb.get('reason') or 'no setup.')
            nums = []
            if d.get('rvol') is not None:
                nums.append(f"RVOL {d['rvol']}x (watch {(d.get('rvol_thresholds') or {}).get('watch')})")
            if d.get('or_width_pct') is not None:
                band = d.get('or_width_band') or []
                nums.append(f"range width {d['or_width_pct']}%" + (f' (allowed {band[0]}-{band[1]}%)' if len(band) == 2 else ''))
            if d.get('net_rr') is not None:
                nums.append(f"R:R {d['net_rr']} (min {d.get('min_rr')})")
            if nums:
                line += ' [' + '; '.join(nums) + ']'
        out.append(line)
    if 'ORB' in by:
        out.append(f"ORB auto-trader: {by['ORB']['reason']}")
    # SMC
    if smc_opp is not None:
        plan = smc_opp.get('trade')
        line = f"SMC: on the radar, score {smc_opp.get('score')} in the {smc_opp.get('zone') or '?'} zone"
        line += ('; trade plan ' + f"{plan.get('side')} {plan.get('entry')} / stop {plan.get('stop')}" if isinstance(plan, dict) and plan
                 else '; no trade plan (no qualifying entry/stop/target)') + '.'
        out.append(line)
    elif smc_dbg is not None:
        n = smc_dbg.get('candles') or 0
        if n < 101:
            out.append(f'SMC: still warming up ({n} of 101 candles), so no score yet.')
        elif smc_dbg.get('score') is None:
            out.append('SMC: no live price yet, so no score.')
        else:
            out.append(f"SMC: score {smc_dbg.get('score')} (needs {threshold}) in the {smc_dbg.get('zone') or '?'} zone - "
                       'below the radar threshold.')
    else:
        out.append('SMC: no SMC data for this stock (scanner off, or not in today\'s scan).')
    if 'SMC' in by:
        out.append(f"SMC auto-trader: {by['SMC']['reason']}")
    return out


def build_timeline(events: list, trail: list, verdicts: list, orders: list) -> list:
    """One time-ordered list of everything that happened to the stock. Pure."""
    rows = []
    for e in events or []:
        rows.append({'at': e.get('time') or '', 'source': 'ORB',
                     'text': f"{e.get('state')}{' (live, provisional)' if e.get('provisional') else ''}"
                             + (f" - {e.get('note')}" if e.get('note') else ''),
                     'state': e.get('state')})
    for s in trail or []:
        bits = [s.get('state') or '']
        if s.get('side'):
            bits.append(s['side'])
        if s.get('entry') is not None:
            bits.append(f"entry {s['entry']} / stop {s.get('stop')} / target {s.get('target')}")
        rows.append({'at': (s.get('at') or '').replace('T', ' ')[:19], 'source': 'STATE', 'text': ' · '.join(bits)
                     + (f" - {s['reason']}" if s.get('reason') else ''), 'state': s.get('state')})
    for v in verdicts or []:
        rows.append({'at': _ist_str(v.get('at')), 'source': f"AUTO {v.get('strategy')}",
                     'text': f"{v.get('side') or ''} {v.get('reason') or ''}".strip(), 'state': v.get('code')})
    for o in orders or []:
        rows.append({'at': _ist_str(o.get('created_at')), 'source': 'ORDER',
                     'text': f"{o.get('side')} {o.get('qty')} @ {o.get('fill_price') or o.get('entry')} - {o.get('status')}",
                     'state': o.get('status')})
    rows.sort(key=lambda r: r['at'] or '')
    return rows


def _ist_str(v) -> str:
    """A naive-UTC DB time (or ISO string) as 'YYYY-MM-DD HH:MM:SS' IST."""
    if not v:
        return ''
    try:
        from datetime import timezone
        from radar.utils import IST
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return str(v)[:19]


def _scanner_id_for(db: Session, user: User) -> str:
    from .. import scanners
    try:
        conn, _ = scanners.effective_broker(db, user)
    except Exception:
        conn = None
    return f'u{conn.user_id}' if conn is not None else ''


def _trail_local(db: Session, user: User, full_symbol: str, day: str) -> list:
    if not _valid_day(day):
        return []
    import os
    from pathlib import Path
    from radar.snapshot import state_trail
    from radar.utils import ROOT
    sid = _scanner_id_for(db, user)
    if not sid:
        return []
    root = os.environ.get('RADAR_TICKSTORE_DIR') or str(Path(ROOT) / 'data' / 'tickstore')
    try:
        return state_trail(root, day, full_symbol, sid)
    except Exception:
        return []


def _trail(db: Session, user: User, full_symbol: str, day: str) -> list:
    from .. import scanners
    if scanners.SCANNER_HOST:
        import urllib.parse
        res = scanners._proxy_internal('state-trail', user.id, '&symbol=' + urllib.parse.quote(full_symbol, safe='')
                                       + '&day=' + urllib.parse.quote(day, safe=''))
        return res.get('trail') or [] if isinstance(res, dict) else []
    return _trail_local(db, user, full_symbol, day)


@router.get('/internal/state-trail')
def internal_state_trail(user_id: int, symbol: str, day: str, request: Request, db: Session = Depends(get_db)):
    """The scanner pod serves one stock's snapshot trail (the snapshots live on its volume). Not public."""
    from fastapi.responses import JSONResponse
    from .. import scanners
    tok = scanners.INTERNAL_TOKEN
    if tok and request.headers.get('X-Internal-Token') != tok:
        return JSONResponse({'error': 'forbidden'}, status_code=403)
    if not _valid_day(day):
        return JSONResponse({'error': 'day must be YYYY-MM-DD'}, status_code=400)
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        return {'trail': []}
    return {'trail': _trail_local(db, u, symbol, day)}


@router.get('/api/stock-drilldown/{symbol}')
def stock_drilldown(symbol: str, day: str = '', user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import scanners
    now = _ist_now()
    today = now.date().isoformat()
    if day and not _valid_day(day):
        from fastapi.responses import JSONResponse
        return JSONResponse({'error': 'day must be YYYY-MM-DD'}, status_code=400)
    day = day or today
    is_today = day == today
    sym = _bare(symbol)
    full = f'NSE:{sym}-EQ'
    verdicts = [{'strategy': v.strategy.upper(), 'side': v.side, 'code': v.code, 'reason': v.reason,
                 'at': v.updated_at.isoformat() if v.updated_at else None}
                for v in db.query(AutoVerdict).filter_by(user_id=user.id, day=day, symbol=sym).all()]
    from datetime import date as _date
    d0 = datetime.combine(_date.fromisoformat(day), datetime.min.time()).replace(tzinfo=now.tzinfo)
    lo, hi = _today_utc_bounds(d0)
    orders = [o.public() for o in db.query(Order).filter(Order.user_id == user.id, Order.created_at >= lo,
                                                          Order.created_at < hi).all()
              if _bare(o.symbol) == sym]
    orb = smc_opp = smc_dbg = None
    events, opening, notes = [], None, []
    if is_today:
        try:
            for r in (scanners.radar_state(db, user) or {}).get('all') or []:
                if _bare(r.get('symbol') or '') == sym:
                    orb, full = r, r.get('symbol') or full
                    break
        except Exception:
            notes.append('The ORB radar could not be read.')
        try:
            rep = scanners.replay_state(db, user, full) or {}
            if rep.get('offline'):
                notes.append(rep.get('reason') or 'The ORB event trail is not available.')
            events, opening = rep.get('events') or [], rep.get('opening')
        except Exception:
            notes.append('The ORB event trail could not be read.')
        try:
            for o in (scanners.smc_state(db, user) or {}).get('opportunities') or []:
                if _bare(o.get('symbol') or '') == sym:
                    smc_opp = o
                    break
        except Exception:
            notes.append('The SMC radar could not be read.')
        try:
            for r in (scanners.smc_debug(db, user) or {}).get('rows') or []:
                if _bare(r.get('symbol') or '') == sym:
                    smc_dbg = r
                    break
        except Exception:
            notes.append('The SMC scores could not be read.')
    else:
        notes.append('An earlier day: the live engine view is gone; the decision trail below comes from that day\'s '
                     'engine-state snapshots.')
    trail = _trail(db, user, full, day)
    row = None
    if orb is not None:
        row = {k: orb.get(k) for k in ('state', 'side', 'price', 'orh', 'orl', 'entry', 'stop', 'target', 'net_rr',
                                        'rvol', 'vwap_proxy', 'score', 'reason', 'decision', 'state_changed_at',
                                        'signal_age_sec', 'last_tick_ist', 'stale', 'provisional', 'entry_status')}
    return {
        'symbol': sym, 'day': day, 'is_today': is_today, 'notes': notes,
        'why': why_no_trade(row, smc_opp, smc_dbg, verdicts, orders) if (is_today or verdicts or orders) else [],
        'orb': {'row': row, 'opening': opening, 'events': events},
        'smc': {'opportunity': smc_opp, 'debug': smc_dbg, 'threshold': 35},
        'verdicts': verdicts, 'orders': orders, 'trail': trail,
        'timeline': build_timeline(events, trail, verdicts, orders),
    }
