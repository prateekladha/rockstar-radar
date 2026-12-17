"""Insights + audit CSV, computed from the user's real trades (Orders)."""
from __future__ import annotations
import csv
import io
import json

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from datetime import timezone

from fastapi import Query

from radar.utils import IST, now_ist

from ..auth import require_user
from ..db import get_db
from ..listing import apply_sort, envelope, paginate
from ..models import Order, SignalLog, User
from .trading import compute_pnl, seed_demo_orders

router = APIRouter(tags=['insights'])

# The two states that represent an actual, tradeable signal (vs. pre-signals like READY/
# BREAKOUT_PENDING). The "Tradeable only" view and the nav 'new' dot both key off this set.
TRADEABLE_STATES = ('CONFIRMED', 'RETEST_READY')

# Whitelisted journal sorts (the client sends a key, never a column). Default is newest-first by
# time added; score is offered as an alternative. Each falls back to a stable tiebreak.
_JOURNAL_SORT = {
    'time': (SignalLog.ts.desc(), SignalLog.id.desc()),
    'score': (SignalLog.score.desc(), SignalLog.ts.desc()),
}


@router.get('/api/insights')
def insights(user: User = Depends(require_user), db: Session = Depends(get_db), mode: str = ''):
    seed_demo_orders(db, user)
    q = db.query(Order).filter_by(user_id=user.id, status='closed')
    # Keep paper, live and simulation separate (matches the global Paper/Actual toggle).
    if user.sim_enabled:
        q = q.filter(Order.sim == 1)
    else:
        q = q.filter(Order.sim == 0)
        if mode in ('paper', 'live'):
            q = q.filter(Order.mode == mode)
    closed = q.order_by(Order.closed_at).all()
    rs = [o.result_r or 0 for o in closed]
    wins = [o for o in closed if (o.pnl or 0) > 0]

    def by_side(side):
        c = [o for o in closed if o.side == side]
        w = [o for o in c if (o.pnl or 0) > 0]
        return {'total': len(c), 'win_rate': round(100 * len(w) / len(c), 1) if c else 0,
                'r': round(sum(o.result_r or 0 for o in c), 2)}

    equity, cum = [], 0.0
    for o in closed:
        cum += o.result_r or 0
        equity.append({'t': o.closed_at.isoformat() if o.closed_at else None,
                       'symbol': o.symbol, 'r': round(cum, 2)})

    # Daily realised P&L (₹) by the trade's IST close date, for the daily bar chart.
    from collections import defaultdict
    from datetime import timezone
    from radar.utils import IST
    _now = now_ist()
    _today = _now.date()
    _ended = _now.strftime('%H:%M') >= '15:30'
    daily = defaultdict(float)
    from radar.utils import load_config as _load_config
    from .. import charges as _charges
    from .trading import net_pnl
    _rates = _charges.rates_from_config(_load_config())
    for o in closed:
        if o.closed_at is None or o.pnl is None:
            continue
        d = (o.closed_at if o.closed_at.tzinfo else o.closed_at.replace(tzinfo=timezone.utc)).astimezone(IST).date()
        # Keep the daily chart consistent with Realised P&L: a day only books after its session ends,
        # so skip today's in-progress session in normal mode. (Sim loops perpetually -> show all.)
        if (not user.sim_enabled) and d == _today and not _ended:
            continue
        daily[d.isoformat()] += net_pnl(o, _rates)        # NET, as the Trades page: live = gross less estimated charges
    daily_pnl = [{'day': k, 'pnl': round(v, 2)} for k, v in sorted(daily.items())]
    # Headline P&L uses the SAME Running/Realised rule as the Trades page (realisation only after the
    # session ends; sim is perpetual so nothing is realised) — so the two pages can never disagree.
    pnl = compute_pnl(db, user, mode)
    # LIVE (owner's rule 2026-12-17): the day figures are FYERS's own - gross from its realised P&L report, the
    # ACTUAL charges from its charges report - kept per day in fyers_day_pnl. This request makes no broker call:
    # it reads what is stored and at most starts one background refresh (server/fyers_pnl.py).
    fyers = None
    if pnl.get('live_view'):
        try:
            from datetime import timedelta
            from .. import fyers_pnl
            frm = _today - timedelta(days=fyers_pnl.MAX_DAYS)
            started = fyers_pnl.refresh_async(db, user, frm, _today)
            fyers = fyers_pnl.day_view(db, user, frm, _today, today_snapshot=pnl.get('broker_pnl'),
                                       open_gross=pnl.get('app_unrealised') or 0.0, now=_now,
                                       session=fyers_pnl.session_day(_now))
            fyers['fetching'] = bool(fyers['fetching'] or started)
            fyers['broker'] = fyers_pnl.broker_state(db, user)      # 'no_broker': nothing will ever be read
            daily_pnl = _merge_daily(daily_pnl, fyers['days'], _today.isoformat(), _ended)
        except Exception as e:
            print(f'[insights] FYERS day view unavailable: {type(e).__name__}')
            fyers = None

    best = max(closed, key=lambda o: o.result_r or 0, default=None)
    worst = min(closed, key=lambda o: o.result_r or 0, default=None)
    return {
        'daily_pnl': daily_pnl,
        'fyers': fyers, 'live_view': bool(pnl.get('live_view')),
        'trades': len(closed),
        'wins': len(wins), 'losses': len(closed) - len(wins),
        'win_rate': round(100 * len(wins) / len(closed), 1) if closed else 0,
        'avg_r': round(sum(rs) / len(rs), 2) if rs else 0,
        'expectancy_r': round(sum(rs) / len(closed), 2) if closed else 0,
        'total_r': round(sum(rs), 2),
        'realised': pnl['realised'], 'running_pnl': pnl['running_pnl'],
        'running_pnl_gross': pnl.get('running_pnl_gross'), 'running_pnl_net': pnl.get('running_pnl_net'),
        'broker_pnl': pnl.get('broker_pnl'),   # live truth from FYERS (realized/unrealized/net), cache-only
        # the app's own trades TODAY (IST day; not zeroed when the session ends), for the app-only fallback tile
        'app_today_gross': pnl.get('app_today_gross'), 'app_today_net': pnl.get('app_today_net'),
        'session_day': pnl.get('session_day'), 'session_is_today': pnl.get('session_is_today'),

        'sim': pnl['sim'],
        'open': pnl['open'],
        'long': by_side('LONG'), 'short': by_side('SHORT'),
        'equity': equity,
        'best': {'symbol': best.symbol, 'r': best.result_r} if best else None,
        'worst': {'symbol': worst.symbol, 'r': worst.result_r} if worst else None,
    }


def _merge_daily(app_daily: list, fyers_days: list, today: str, ended: bool) -> list:
    """The Daily P&L bars for a live account: per ended day FYERS's NET where its reports have both gross and
    charges ('fyers_net'), FYERS's GROSS where the charges are still to come ('fyers_gross', provisional), and the
    app's own figure where FYERS has published nothing for the day ('app', an estimate from app trades only). Every
    bar carries its `basis`; today's session is left out until it has ended."""
    merged = {d['day']: dict(d, basis='app') for d in app_daily}
    for r in fyers_days:
        k = r['day']
        if r.get('source') != 'fyers' or (k == today and not ended):
            continue
        if r.get('net') is not None:
            merged[k] = {'day': k, 'pnl': r['net'], 'basis': 'fyers_net'}
        elif r.get('gross') is not None:
            merged[k] = {'day': k, 'pnl': r['gross'], 'basis': 'fyers_gross'}
    return [merged[k] for k in sorted(merged)]


@router.post('/api/insights/fyers-day/{day}/reread')
def fyers_day_reread(day: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Read one of the signed-in user's stored days from FYERS again: the day stops being final and is queued (in
    the background, throttled). For a day whose figures look wrong."""
    from datetime import date as _date
    from .. import fyers_pnl
    try:
        _date.fromisoformat(day)
    except ValueError:
        return {'ok': False, 'error': 'bad day'}
    why = fyers_pnl.request_reread(db, user, day)     # 'queued' | 'none' | 'no_login' | 'busy'
    return {'ok': why == 'queued', 'reason': why, 'day': day}


@router.get('/api/insights/fyers-day/{day}')
def fyers_day(day: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """One stored FYERS day for the signed-in user: per-symbol realised P&L, the charges as FYERS reports them, and
    the trades whose order is not one of the app's (hand-placed). Reads the database only."""
    from datetime import date as _date
    from ..models import FyersDayPnl
    try:
        day = _date.fromisoformat(day).isoformat()
    except ValueError:
        return {'day': day, 'found': False, 'error': 'bad day'}
    r = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == day).first()
    if r is None:
        return {'day': day, 'found': False}
    return {'day': day, 'found': True, 'gross': r.gross, 'charges': r.charges, 'net': r.net, 'final': bool(r.final),
            'per_symbol': r.per_symbol or [], 'charges_breakdown': r.charges_breakdown or {},
            'manual_trades': r.manual_trades or [], 'swing_gross': r.swing_gross or 0.0, 'notes': r.notes,
            'fo_gross': r.fo_gross or 0.0, 'other_gross': r.other_gross or 0.0, 'reverified': bool(r.reverified),
            'fetched_at': r.fetched_at.isoformat() if r.fetched_at else None}


def _acted_symbols(db, user_id, day):
    """Symbols the user placed an order on during `day` (IST) — to mark opportunities as acted."""
    orders = db.query(Order).filter_by(user_id=user_id).all()
    acted = set()
    for o in orders:
        # Order.created_at is naive UTC; compare its IST calendar day.
        ts = o.created_at
        if ts is None:
            continue
        try:
            d = (ts.replace(tzinfo=timezone.utc).astimezone(IST)).date().isoformat()
        except Exception:
            d = None
        if d == day:
            acted.add((o.symbol or '').split(':')[-1].replace('-EQ', ''))
    return acted


@router.get('/api/journal')
def journal(user: User = Depends(require_user), db: Session = Depends(get_db),
            day: str = '', q: str = '', side: str = '', view: str = 'all', sort: str = 'time',
            page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200)):
    """The day's opportunities (what the radar flagged) + whether the user acted on each.

    Fully server-driven: the `view` (all | tradeable), `side`, `q` search and `sort` are all applied
    in the DB, and only the requested page is returned — so a 'Tradeable only' page is a full page of
    tradeable rows, never 3-of-25 after a browser-side filter."""
    day = day or now_ist().date().isoformat()
    query = db.query(SignalLog).filter_by(user_id=user.id, day=day)
    if q:
        query = query.filter(SignalLog.symbol.ilike(f'%{q}%'))
    if side:
        query = query.filter(SignalLog.side == side.upper())
    if view == 'tradeable':
        query = query.filter(SignalLog.state.in_(TRADEABLE_STATES))
    query = apply_sort(query, sort, _JOURNAL_SORT, 'time')
    total, items = paginate(query, page, page_size)
    acted = _acted_symbols(db, user.id, day)

    def row(s):
        sym_short = (s.symbol or '').split(':')[-1].replace('-EQ', '')
        return {'id': s.id, 'ts': s.ts.isoformat() if s.ts else None, 'symbol': s.symbol,
                'side': s.side, 'state': s.state, 'score': s.score, 'entry': s.entry,
                'stop': s.stop, 'target': s.target, 'net_rr': s.net_rr, 'rvol': s.rvol,
                'provisional': bool(s.provisional), 'note': s.note, 'outcome': s.outcome,
                'via': getattr(s, 'strategy', None) or 'ORB',
                'timeline': s.timeline or [], 'acted': sym_short in acted}

    days = [d[0] for d in db.query(SignalLog.day).filter_by(user_id=user.id)
            .distinct().order_by(SignalLog.day.desc()).limit(30).all() if d[0]]
    return envelope(total, page, page_size, items=[row(s) for s in items], day=day, days=days)


@router.get('/api/audit.csv')
def audit_csv(user: User = Depends(require_user), db: Session = Depends(get_db)):
    seed_demo_orders(db, user)
    rows = db.query(Order).filter_by(user_id=user.id).order_by(Order.created_at.desc()).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['placed', 'closed', 'symbol', 'side', 'qty', 'entry', 'stop', 'target',
                'exit', 'status', 'mode', 'source', 'exit_reason', 'gross_pnl', 'charges',
                'pnl_net', 'result_r', 'margin_used'])
    for o in rows:
        w.writerow([o.created_at, o.closed_at, o.symbol, o.side, o.qty, o.entry, o.stop,
                    o.target, o.exit_price, o.status, o.mode, o.source, o.exit_reason,
                    o.gross_pnl, o.charges, o.pnl, o.result_r, o.margin_used])
    return StreamingResponse(iter([buf.getvalue()]), media_type='text/csv',
                             headers={'Content-Disposition': 'attachment; filename=rockstar_trades.csv'})


@router.get('/api/insights/strategy-review')
def strategy_review(user: User = Depends(require_user), db: Session = Depends(get_db),
                    mode: str = 'paper'):
    """End-of-session strategy review (docs/PAPER_LIVE_PARITY.md): SMC realised R by entry-score
    bucket (to validate/kill the auto-trade score gate), a cost summary (gross vs charges vs net),
    and a breakdown of how trades exited. Computed from the user's own closed trades."""
    from radar.smc_engine import score_bucket_report
    q = db.query(Order).filter_by(user_id=user.id, status='closed')
    q = q.filter(Order.sim == (1 if user.sim_enabled else 0))
    if not user.sim_enabled and mode in ('paper', 'live'):
        q = q.filter(Order.mode == mode)
    closed = q.all()

    # SMC score buckets — pull the entry score from the features snapshot captured at entry.
    samples = []
    for o in closed:
        if o.source != 'auto_smc':
            continue
        score = None
        if o.features:
            try:
                score = (json.loads(o.features) or {}).get('score')
            except (ValueError, TypeError):
                score = None
        samples.append({'score': score, 'result_r': o.result_r, 'pnl': o.pnl})

    gross = round(sum(o.gross_pnl or 0.0 for o in closed), 2)
    charges = round(sum(o.charges or 0.0 for o in closed), 2)
    net = round(sum(o.pnl or 0.0 for o in closed), 2)
    exits: dict[str, int] = {}
    for o in closed:
        exits[o.exit_reason or 'other'] = exits.get(o.exit_reason or 'other', 0) + 1
    return {
        'mode': 'sim' if user.sim_enabled else mode,
        'trades': len(closed),
        'costs': {'gross_pnl': gross, 'charges': charges, 'net_pnl': net,
                  'charges_pct_of_gross': round(100 * charges / abs(gross), 1) if gross else None},
        'exit_reasons': exits,
        'smc_score_buckets': score_bucket_report(samples),
    }
