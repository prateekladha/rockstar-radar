"""Trading: place orders, track positions, realised/open P&L. Paper mode by default
(confirmed, never auto-fired). Orders are the source of truth for Journal + Insights."""
from __future__ import annotations
import functools
import os
from datetime import datetime, timedelta
from math import floor

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from radar.control import user_settings

from .. import decision_log
from ..auth import require_user
from ..db import get_db
from ..listing import apply_sort
from ..models import BrokerConnection, Order, User
from ..watchpins import bare as _bare

# Whitelisted order-history sorts (client sends a key, never a column). Default newest-first.
_ORDERS_SORT = {
    'time': (Order.created_at.desc(), Order.id.desc()),            # placed, newest first
    'time_asc': (Order.created_at.asc(), Order.id.asc()),          # placed, oldest first
    'exit': (Order.closed_at.desc().nullslast(), Order.id.desc()),  # exit, newest first (open/working last)
    'exit_asc': (Order.closed_at.asc().nullslast(), Order.id.asc()),
    'pnl': (Order.pnl.desc(), Order.created_at.desc()),
    'rr': (Order.result_r.desc(), Order.created_at.desc()),
}

router = APIRouter(prefix='/api', tags=['trading'])


def _logged(what: str):
    """Decision log (server/decision_log.py) around a handler: PURE RECORDING. The handler runs exactly as written
    and its reply is returned untouched; the log looks at the order before, and at the reply after the handler has
    finished (the order is sent and saved by then). Neither call can raise."""
    def deco(fn):
        @functools.wraps(fn)
        async def handler(*args, **kwargs):
            snap = decision_log.before(fn, args, kwargs)
            res = await fn(*args, **kwargs)
            decision_log.after(what, snap, res)
            return res
        return handler
    return deco


def _scope(query, user: User, mode: str):
    """Scope a user's orders to one context so paper, live and simulation never mix.
    In simulation (user.sim_enabled) -> only sim orders; otherwise real orders of the given mode."""
    if user.sim_enabled:
        return query.filter(Order.sim == 1)
    query = query.filter(Order.sim == 0)
    if mode in ('paper', 'live'):
        query = query.filter(Order.mode == mode)
    return query

# Demo closed trades so a new user's Journal / Insights / P&L are populated.
_SAMPLE = [
    ('NSE:BHARTIARTL-EQ', 'LONG', 1004.7, 1003.0, 1015.0, 1015.0),
    ('NSE:HINDALCO-EQ', 'SHORT', 556.0, 557.68, 548.8, 548.8),
    ('NSE:TRENT-EQ', 'LONG', 5620.0, 5602.0, 5710.0, 5602.0),
    ('NSE:MCX-EQ', 'LONG', 6420.0, 6395.0, 6560.0, 6560.0),
    ('NSE:SBIN-EQ', 'SHORT', 842.0, 846.0, 820.0, 846.0),
    ('NSE:TATAMOTORS-EQ', 'LONG', 988.0, 984.0, 1008.0, 1008.0),
    ('NSE:INFY-EQ', 'SHORT', 1875.0, 1882.0, 1840.0, 1875.0),
    ('NSE:RELIANCE-EQ', 'LONG', 2940.0, 2930.0, 2985.0, 2985.0),
    ('NSE:AXISBANK-EQ', 'SHORT', 1180.0, 1186.0, 1150.0, 1186.0),
    ('NSE:LT-EQ', 'LONG', 3650.0, 3636.0, 3710.0, 3710.0),
]


def _close_fields(side, entry, stop, exit_price, qty):
    direction = 1 if side == 'LONG' else -1
    pnl = round((exit_price - entry) * qty * direction, 2)
    rps = abs(entry - stop) or 1
    result_r = round((exit_price - entry) * direction / rps, 2)
    return pnl, result_r


def seed_demo_orders(db: Session, user: User) -> None:
    # Only ever populate fake trades for the public marketing demo. Real users see their own
    # paper trades (placed from radar signals) — empty until they take their first trade.
    if os.environ.get('RADAR_DEMO') != '1':
        return
    if db.query(Order).filter_by(user_id=user.id).count() > 0:
        return
    base = datetime.utcnow() - timedelta(days=1)
    for i, (sym, side, entry, stop, tgt, ex) in enumerate(_SAMPLE):
        qty = int(floor(6000 / abs(entry - stop)))
        pnl, r = _close_fields(side, entry, stop, ex, qty)
        db.add(Order(user_id=user.id, created_at=base + timedelta(minutes=i * 13),
                     closed_at=base + timedelta(minutes=i * 13 + 40), symbol=sym, side=side,
                     qty=qty, entry=entry, stop=stop, target=tgt, exit_price=ex,
                     status='closed', mode='paper', source='signal', pnl=pnl, result_r=r,
                     note='Opening-range breakout, retest entry.'))
    db.commit()


def _paginate(q, page, page_size):
    total = q.count()
    items = q.offset((page - 1) * page_size).limit(page_size).all()
    return total, items


def _broker_cap_error(db: Session, user: User, sdata: dict, funds: float, need: float, advice: str) -> str | None:
    """The user's "share of FYERS balance usable" cap (max_broker_capital_pct), one rule for Confirm, the manual order
    form and (in the engine's own gate) the auto entries: margin already blocked on the platform's live rows, auto
    and manual (order_engine.committed_margin), plus
    this order's margin must stay within pct% of the broker funds. None when it fits or no cap is set (100%)."""
    try:
        pct = float(sdata.get('max_broker_capital_pct', 100) or 100)
    except (TypeError, ValueError):
        pct = 100.0
    if pct >= 100:
        return None
    from ..order_engine import committed_margin
    committed = committed_margin(db, user, 'live')          # auto AND manual rows that recorded their margin
    cap = funds * pct / 100.0
    if committed + need > cap + 1e-6:
        return (f'This would exceed your {pct:.0f}% broker-capital cap — margin in use ₹{committed:,.0f} + this '
                f'₹{need:,.0f} > cap ₹{cap:,.0f}. {advice}')
    return None


def _intraday_shortfall(app_id: str, token: str, symbol: str, side: str, qty: int, entry: float,
                        balance: float, out: dict | None = None) -> str | None:
    """Why a live manual order does not fit the account, or None when it does.

    The order is an INTRADAY one, so what it needs is FYERS's intraday MARGIN for it - not the full value of the
    shares (owner's case 2026-12-18: a sell of 7 FORCEMOT was refused for "needing" its full ₹1.76 lakh, as a delivery
    order would). The margin and what is available come from FYERS's own calculator - the same figures Confirm and the
    auto entries read. (The max_broker_capital_pct cap is a separate check: _broker_cap_error.) Only if that cannot be read does the old full-value comparison apply (never a looser one)."""
    from ..broker_orders import OrderError, fetch_order_margin
    from ..order_engine import _fy_symbol
    try:
        m = fetch_order_margin(app_id, token, symbol=_fy_symbol(symbol), qty=int(qty), side=side)
        need, avail = float(m['margin_total']), float(m['margin_avail'])
    except (OrderError, KeyError, TypeError, ValueError):
        need = avail = None
    if out is not None:          # what the order blocks, for the cap check that follows (no second broker call)
        out['need'] = need if (need is not None and need > 0) else entry * qty
        out['margin'] = need if (need is not None and need > 0) else None     # FYERS's own figure only
    if need is not None and need > 0:
        if need > avail + 1e-6:
            return (f'Not enough margin for this intraday order: FYERS needs ₹{round(need):,} for it and '
                    f'₹{round(avail):,} is available. Add funds or reduce the quantity.')
        return None
    cost = entry * qty
    if balance <= 0 or cost > balance + 1e-6:
        return (f"FYERS's intraday margin for this order could not be read, so it was checked against its full "
                f'value: ~₹{round(cost):,} against an available balance of ₹{round(balance):,}. Try again in a '
                'moment, or reduce the quantity.')
    return None


@router.post('/orders')
@_logged('place')
async def place_order(request: Request, user: User = Depends(require_user),
                      db: Session = Depends(get_db)):
    b = await request.json()

    def num(key, required=False):
        v = b.get(key)
        if v in (None, ''):
            if required:
                raise ValueError(f'{key} is required')
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            raise ValueError(f'{key} must be a number')

    symbol = (b.get('symbol') or '').strip()
    side = (b.get('side') or '').upper()
    try:
        qty = int(b.get('qty'))
        entry = num('entry', required=True)
        stop = num('stop')
        target = num('target')
    except (TypeError, ValueError) as e:
        return JSONResponse({'error': str(e) if 'required' in str(e) or 'number' in str(e)
                             else 'Quantity must be a whole number.'}, status_code=400)
    if not symbol:
        return JSONResponse({'error': 'Symbol is required.'}, status_code=400)
    if side not in ('LONG', 'SHORT'):
        return JSONResponse({'error': 'Side must be Long or Short.'}, status_code=400)
    if qty <= 0:
        return JSONResponse({'error': 'Quantity must be greater than 0.'}, status_code=400)
    if entry <= 0 or (stop is not None and stop <= 0) or (target is not None and target <= 0):
        return JSONResponse({'error': 'Prices must be greater than 0.'}, status_code=400)
    long = side == 'LONG'
    if stop is not None and (stop >= entry if long else stop <= entry):
        return JSONResponse({'error': f"The stop must be {'below' if long else 'above'} the entry for a "
                                      f"{'long' if long else 'short'}."}, status_code=400)
    if target is not None and (target <= entry if long else target >= entry):
        return JSONResponse({'error': f"The target must be {'above' if long else 'below'} the entry for a "
                                      f"{'long' if long else 'short'}."}, status_code=400)
    # Simulation is self-contained: paper only, no broker needed.
    sim = bool(user.sim_enabled)
    own = None
    if not sim:
        # Trading requires the user's OWN broker — never a teammate's/admin's shared broker.
        own = (db.query(BrokerConnection)
               .filter(BrokerConnection.user_id == user.id, BrokerConnection.broker == 'fyers',
                       BrokerConnection.app_id.isnot(None), BrokerConnection.secret_enc.isnot(None))
               .first())
        if own is None:
            return JSONResponse({'error': 'Connect your own broker before placing trades.',
                                 'need_broker': True}, status_code=403)

    # Mode is a PER-USER setting (admin-set on the team page); simulation forces paper.
    mode = 'paper' if sim else (user.trading_mode or 'paper')
    order_type = (b.get('order_type') or 'limit').lower()

    from radar.utils import load_config
    cfg = load_config()
    sdata = user_settings(user.settings.data if user.settings else None)
    risk_pct = float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0)

    broker_oid = None
    blocks: dict = {}
    if mode == 'live':
        from .. import scanners
        from ..broker_orders import OrderError, fetch_funds, place_live_order
        from ..crypto import decrypt
        if not own.token_enc or not scanners._token_is_fresh_today(own):
            return JSONResponse({'error': 'Log in to your broker for today before placing a live '
                                 'order.', 'need_login': True}, status_code=403)
        if not stop:
            return JSONResponse({'error': 'A live order needs a stop. The app places it at the broker as '
                                 'soon as the entry fills.'}, status_code=400)
        from ..order_engine import _manual_positions, _fyers_held
        if _bare(symbol) in _manual_positions(db, user) or _bare(symbol) in _fyers_held(db, user):
            # Same rule as Confirm and the auto entries: never a second row next to a position held in FYERS outside the
            # app (or adopted from it) - the two would net into one broker position.
            return JSONResponse({'error': 'Not placed: you hold this stock in FYERS outside the app (or the platform '
                                 'manages a position you placed there), so a new app order is not opened in it.'},
                                status_code=409)
        from ..order_engine import _account_gate, _price_map, _trading_capital
        blocked, why, _ = _account_gate(db, user, sdata, cfg,
                                        _trading_capital(db, user, sdata, cfg, for_loss_limit=True),
                                        _price_map(db, user), mode='live')   # the live book's limits
        if blocked:   # trading stopped, daily loss limit hit, or the book is full
            return JSONResponse({'error': f'Not placed: {why}.'}, status_code=409)
        # Live capital comes from the BROKER (not Settings). Insufficient funds -> clear message,
        # never a silent fall back to paper.
        token = decrypt(own.token_enc) or ''
        try:
            capital = fetch_funds(own.app_id, token)
        except OrderError as e:
            return JSONResponse({'error': 'Could not read your broker balance to place a live '
                                 'order: ' + str(e)}, status_code=400)
        short = _intraday_shortfall(own.app_id, token, symbol, side, qty, entry, capital, blocks)
        if short:
            return JSONResponse({'error': short}, status_code=400)
        # The same "share of FYERS balance usable" cap Confirm and the auto entries obey (owner 2026-12-18).
        over = _broker_cap_error(db, user, sdata, capital, blocks.get('need') or entry * qty,
                                 'Raise the cap in My settings or reduce the quantity.')
        if over:
            return JSONResponse({'error': over}, status_code=400)
        # Risk ceiling: the SAME intraday capital the engine sizes from (server/capital.py: one account, one
        # capital - FYERS cash this morning less the swing share, plus today's booked P&L).
        from ..order_engine import _effective_capital
        intraday = _trading_capital(db, user, sdata, cfg)
        if not intraday:
            return JSONResponse({'error': "Today's account figure has not been read from FYERS yet (it is taken "
                                 'once you are logged in), or no intraday capital is left after the swing '
                                 'share. No live order is placed.'}, status_code=409)
        intraday = _effective_capital(db, user, float(intraday), sdata, cfg)
        from ..order_engine import _cap_qty
        # A MANUAL order's size limit is FYERS's own intraday leverage for that stock (owner 2026-12-18: "get the
        # multiple from FYERS"): the margin check above already proved FYERS will fund it, and the risk rule below
        # still bounds the loss. The engine's 1x-capital cap on one position's value stays for the AUTO entries (it
        # stops a tight stop sizing one trade to the whole account) and applies here only when FYERS's margin could
        # not be read.
        if blocks.get('margin') is None and _cap_qty(qty, entry, intraday, cfg) < qty:
            return JSONResponse({'error': f"FYERS's margin for this order could not be read, so the platform's own "
                                 f'limit applies: this position (₹{round(entry * qty):,}) is larger than '
                                 f'{cfg.get("max_position_notional_mult", 1.0)}× your intraday capital '
                                 f'₹{round(intraday):,}. Try again in a moment, or lower the quantity.'}, status_code=400)
        max_risk = intraday * risk_pct / 100 if risk_pct else 0
        # A MARKET order fills at the current price, not at the entry typed in the form: its risk is measured from
        # whichever of the two is farther from the stop (when the stock has a live price here).
        risk_ref = entry
        if order_type == 'market' and stop:
            try:
                _cmp = _price_map(db, user).get(_bare(symbol))
            except Exception:
                _cmp = None
            if _cmp:
                risk_ref = max(float(_cmp), entry) if side == 'LONG' else min(float(_cmp), entry)
        if stop and max_risk and abs(risk_ref - stop) * qty > max_risk + 1e-6:
            return JSONResponse({'error': f'This trade risks ₹{round(abs(risk_ref - stop) * qty):,} — '
                                 f'over your limit of ₹{round(max_risk):,} ({risk_pct}% of your intraday '
                                 f'capital ₹{round(intraday):,}). Lower the quantity or tighten the '
                                 'stop.'}, status_code=400)
        # The broker call happens BELOW, after the row is saved: an order must never exist at the broker
        # without a local row that carries its tag.
    else:
        # Paper risk ceiling: the paper account's intraday slice (server/capital.py), as the engine uses.
        from ..order_engine import _cap_qty, _effective_capital as _ec, _trading_capital as _tc
        capital = float(_tc(db, user, sdata, cfg) or 0)
        if capital <= 0:
            return JSONResponse({'error': 'No intraday capital in your paper account (the swing share takes all of '
                                 'it). Lower the swing share or raise the paper account capital.'}, status_code=409)
        capital = _ec(db, user, capital, sdata, cfg)
        if _cap_qty(qty, entry, capital, cfg) < qty:
            return JSONResponse({'error': f'This position (₹{round(entry * qty):,}) is larger than one position may '
                                 f'be: {cfg.get("max_position_notional_mult", 1.0)}× your intraday capital '
                                 f'₹{round(capital):,}. Lower the quantity.'}, status_code=400)
        max_risk = capital * risk_pct / 100 if (capital and risk_pct) else 0
        if stop and max_risk and abs(entry - stop) * qty > max_risk + 1e-6:
            return JSONResponse({'error': f'This trade risks ₹{round(abs(entry - stop) * qty):,} — '
                                 f'over your limit of ₹{round(max_risk):,} ({risk_pct}% of '
                                 f'₹{round(capital):,}). Lower the quantity or tighten the stop.'},
                                status_code=400)

    # New orders start as PENDING (working). They become `open` only when actually filled — paper by
    # the live feed (below / by the engine), live by broker sync. Only truly-closed orders book P&L.
    o = Order(user_id=user.id, symbol=symbol, side=side, qty=qty, entry=entry,
              stop=stop, target=target, status='pending', order_type=order_type, mode=mode,
              sim=1 if sim else 0, broker_order_id=broker_oid,
              # the margin FYERS blocks for it (live only), so it counts towards the balance-share cap and the
              # capital bar like an auto entry does (order_engine.committed_margin)
              margin_used=(blocks.get('margin') if mode == 'live' else None),
              # only the two sources an order placed by hand can carry: the form ('manual') or the radar's
              # place-order button ('signal'). A client can never label its order as the engine's or FYERS's.
              source=(b.get('source') if b.get('source') in ('manual', 'signal') else 'manual'), note=b.get('note'))
    db.add(o)
    # Log the SMC confluence snapshot at entry so the trader's REAL trades become labelled training
    # data for the honest auto-trade path (edge = the trader). Best-effort; never blocks the order.
    try:
        from .. import scanners, trade_features
        st = scanners.smc_state(db, user)
        snap = next((op.get('confluence') for op in (st.get('opportunities') or [])
                     if _bare(op.get('symbol', '')) == _bare(symbol)), None)
        if snap:
            trade_features.record_features(o, {'confluence': snap, 'side': side, 'source': o.source})
    except Exception:
        pass
    db.commit()
    db.refresh(o)
    if mode == 'live':
        # Same contract as the engine's entries: saved row first, tagged order, app-managed stop/target legs
        # after the fill (no broker bracket), and a lost reply keeps the row so the engine can match it.
        from ..broker_orders import BrokerUncertain
        from ..order_engine import _fy_symbol
        o.exit_sent_at = datetime.utcnow()           # entry send time (grace clock while unconfirmed)
        db.commit()
        try:
            o.broker_order_id = place_live_order(own.app_id, token, symbol=_fy_symbol(symbol), side=side,
                                                 qty=qty, entry=entry, stop=stop, target=target,
                                                 order_type=order_type, bracket=False, order_tag=f'rr{o.id}')
        except BrokerUncertain:
            o.note = ((o.note or '') + ' [LIVE UNCONFIRMED: no reply from broker]')[:255]
        except OrderError as e:
            o.status, o.closed_at = 'rejected', datetime.utcnow()
            o.note = ((o.note or '') + f' [LIVE REJECTED: {str(e)[:80]}]')[:255]
            db.commit()
            return JSONResponse({'error': 'Broker rejected the order: ' + str(e)}, status_code=400)
        db.commit()
        db.refresh(o)
    # Paper: if the market has already traded through the entry, fill it immediately so it shows as
    # an open position at once (otherwise the engine fills it on its next pass, within seconds).
    if mode == 'paper':
        try:
            from ..order_engine import _price_map, process_paper
            px = _price_map(db, user).get(_bare(symbol))
            if px is not None and process_paper(o, px):
                db.commit()
                db.refresh(o)
        except Exception as e:
            print(f'immediate paper fill skipped: {e}')
    return o.public()


@router.post('/orders/{oid}/close')
@_logged('close')
async def close_order(oid: int, request: Request, user: User = Depends(require_user),
                      db: Session = Depends(get_db)):
    from ..order_engine import _price_map, mark_closed
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status != 'open':
        return JSONResponse({'error': 'Only a filled, open position can be closed. A working order '
                             'that has not filled yet should be cancelled instead.'}, status_code=400)
    b = await request.json()
    live_px = _price_map(db, user).get(_bare(o.symbol))
    # Live: square off at the broker (user-initiated — the only place we fire an exit order).
    if o.mode == 'live':
        # Real exit: cancel the legs, exit what is actually held, and let the broker's fill close the row.
        from ..order_engine import _exit_live, _live_creds
        app_id, token = _live_creds(db, user)
        if not (app_id and token):
            return JSONResponse({'error': 'Log in to your broker for today to close this live '
                                 'position.', 'need_login': True}, status_code=403)
        if not _exit_live(db, user, app_id, token, o, 'manual'):
            db.commit()
            return JSONResponse({'error': 'The exit could not be sent to the broker. The position is still '
                                 'open and its stop order is being restored. Try again in a few seconds.'},
                                status_code=502)
        db.commit()
        return o.public()   # status stays "open" with closing=true until the fill is confirmed
    # With no price given and none from the feed: the entry fill, flat - never the target (a winner nobody made),
    # the same rule as the engine's paper exits (order_engine._paper_exit_price).
    blind = not (b.get('exit_price') or live_px)
    exit_price = float(b.get('exit_price') or live_px or o.fill_price or o.entry)
    # Tag the manual exit so the auto-trader won't fight the override by re-entering this symbol today.
    if blind:
        from ..order_engine import _NO_PRICE_NOTE
        mark_closed(o, exit_price, note=((o.note or '')[:255 - len(_NO_PRICE_NOTE)] + _NO_PRICE_NOTE).strip(), reason='manual')
    else:
        mark_closed(o, exit_price, reason='manual')
    db.commit()
    return o.public()


_READ = object()             # "read the price yourself"; None means it was read and there is none


def _confirm_stale_error(db: Session, user: User, o: Order, px=_READ):
    """The stop / target must still be on the right side of the current price at Confirm - otherwise the signal is
    stale (a live broker stop would be instantly in-the-money or rejected; a paper one would book at once). No live
    price: no verdict here (live: the broker's own checks are the guard). Returns an error JSONResponse, or None."""
    from ..order_engine import _price_map
    cmp_ = _price_map(db, user).get(_bare(o.symbol)) if px is _READ else px
    if cmp_:
        stale = ((o.side == 'LONG' and o.stop is not None and o.stop >= cmp_) or
                 (o.side == 'SHORT' and o.stop is not None and o.stop <= cmp_))
        if stale:
            return JSONResponse({'error': 'Stale signal — price has moved to/through the stop. Skip it and '
                                 'wait for a fresh setup.'}, status_code=409)
        past_target = (o.target and ((o.side == 'LONG' and o.target <= cmp_) or
                                     (o.side == 'SHORT' and o.target >= cmp_)))
        if past_target:
            return JSONResponse({'error': 'Stale signal — price is already past the target. Skip it.'},
                                status_code=409)
    return None


def _revalidate_live_confirm(db: Session, user: User, o: Order, app_id: str, token: str, qty: int | None = None):
    """A SEMI ticket may be confirmed long after it was prepared, so re-check it against NOW before firing
    real money: (a) the stop/target must still be on the right side of the current price — otherwise the
    signal is stale (the broker stop would be instantly in-the-money or rejected); (b) the order must still
    fit the broker's live margin AND the user's max_broker_capital_pct cap (`qty`: the quantity that will be
    sent, when Confirm has reduced it). Returns an error JSONResponse to block the fire (the user can Skip), or None
    to proceed."""
    from ..order_engine import _fy_symbol
    from ..broker_orders import OrderError, fetch_funds, fetch_order_margin
    stale = _confirm_stale_error(db, user, o)
    if stale is not None:
        return stale
    try:
        funds = fetch_funds(app_id, token)
        m = fetch_order_margin(app_id, token, symbol=_fy_symbol(o.symbol), qty=qty or o.qty, side=o.side)
    except OrderError as e:
        return JSONResponse({'error': f'Could not verify funds/margin with the broker: {e}'}, status_code=400)
    need, avail = m['margin_total'], m['margin_avail']
    if need > avail + 1e-6:
        return JSONResponse({'error': f'Not enough margin to fire now — needs ₹{need:,.0f}, available '
                             f'₹{avail:,.0f}.'}, status_code=400)
    sdata = user_settings(user.settings.data if user.settings else None)
    over = _broker_cap_error(db, user, sdata, funds, need, 'Raise the cap or skip.')
    if over:
        return JSONResponse({'error': over}, status_code=400)
    return None


_CONFIRMED_MARK = ' [CONFIRMED]'


def _with_mark(note, mark: str) -> str:
    """`note` with `mark` at its end, within the 255-character column: the START of a long note gives way, never the
    mark (a cut mark would let the engine treat a confirmed order as its own to replace)."""
    note = note or ''
    if mark.strip() in note:
        return note[:255]
    keep = 255 - len(mark)
    return (note[-keep:] if len(note) > keep else note) + mark


@router.post('/orders/{oid}/confirm')
@_logged('confirm')
async def confirm_order(oid: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """SEMI mode: the user confirms an `awaiting` auto order -> fire it now. Live places the real
    FYERS order (plain entry; B1 protective legs are attached at fill by _sync_live); paper releases it to
    the sim fill. A live order requires a protective stop (B1) and is re-validated against the current
    price + funds (the ticket may be stale)."""
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status != 'awaiting':
        if o.status == 'cancelled' and o.exit_reason == 'replaced':
            return JSONResponse({'error': 'Not placed: this ORB ticket was just replaced by a newer ticket for the same '
                                 'signal. Check the new ticket and confirm that one.'}, status_code=409)
        return JSONResponse({'error': 'This order is not awaiting confirmation.'}, status_code=400)
    def _claim() -> bool:
        """Atomically move awaiting -> pending. Only ONE of several simultaneous confirms (double tap, two
        devices, a retry) wins; the rest see zero rows changed and must not place anything."""
        # The [CONFIRMED] mark is written BY the claim (same UPDATE): from the moment the row is the owner's, the
        # engine's replace-don't-stack never touches it (order_engine._orb_replaceable).
        q = db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting')
        vals = {'status': 'pending', 'exit_sent_at': datetime.utcnow(),
                'note': _with_mark(note_before, _CONFIRMED_MARK)}
        if fit:
            # The quantity reduced to the risk limit is written BY the claim, and only over the quantity that was
            # checked: an edit made meanwhile changes zero rows here and is never overwritten.
            q = q.filter(Order.qty == checked[0])
            vals.update(qty=fit['qty'], note=_with_mark(
                (note_before or '') + f" [qty {checked[0]} -> {fit['qty']} to stay within the risk limit]",
                _CONFIRMED_MARK))
            if margin_before and checked[0]:
                vals['margin_used'] = round(margin_before * fit['qty'] / checked[0], 2)
        n = q.update(vals, synchronize_session=False)
        db.commit()
        db.refresh(o)
        if n == 0 and fit and o.status == 'awaiting':
            lost['edited'] = True            # still waiting, so no other Confirm won: its quantity was changed
            return False
        if n == 1 and (o.qty, o.stop, o.entry, o.order_type) != (fit.get('qty', checked[0]), *checked[1:]):
            # The quantity or stop was edited (another tab / the other pod) after this request read and validated the
            # ticket. Nothing is fired on values nobody checked: the ticket goes back to awaiting - WITH the mark of an
            # edited ticket, which the claim has just written over: without it the next Confirm would treat the
            # owner's own figures as the engine's.
            db.query(Order).filter(Order.id == o.id, Order.status == 'pending', Order.broker_order_id.is_(None)) \
                .update({'status': 'awaiting', 'exit_sent_at': None, 'note': _with_mark(note_before, ' ' + _EDITED),
                         **handed_back()},
                        synchronize_session=False)
            db.commit()
            db.refresh(o)
            lost['edited'] = True
            return False
        if n == 1:
            # Two Confirms at once (two tickets, one free slot) can both pass the account gate before either
            # claims. Re-count now that this ticket is claimed: over the limit -> hand it back and refuse.
            full = _over_position_limit()
            if full:
                db.query(Order).filter(Order.id == o.id, Order.status == 'pending', Order.broker_order_id.is_(None)) \
                    .update({'status': 'awaiting', 'exit_sent_at': None, 'note': note_before, **handed_back()},
                        synchronize_session=False)
                db.commit()
                db.refresh(o)
                lost['full'] = full
                return False
        return n == 1

    def handed_back() -> dict:
        """A ticket returned to awaiting gets back the quantity (and its margin figure) Confirm had reduced."""
        return {'qty': checked[0], 'margin_used': margin_before} if fit else {}

    def _sized(last: bool = False):
        """SMC: stop / target still on the right sides, and the risk at THIS moment's price within the limit - reducing
        the quantity in `fit` when that is what it takes (only ever down). `last`: the measurement right before the
        claim - the net reward:risk is checked on that same price, and a price that was there a moment ago but cannot
        be read now refuses (the plan price would be the wrong one to measure from). One price read for all of it.
        Returns an error reply, or None."""
        from radar.utils import load_config as _lc3
        from ..order_engine import _smc_rr_now_why
        try:
            px = _price_map(db, user).get(_bare(o.symbol))
        except Exception:
            px = None
        if last and not px and seen.get('px'):
            return JSONResponse({'error': 'Not placed: the live price could not be read just now. Try again in a '
                                 'moment.'}, status_code=409)
        seen['px'] = px
        now = {}
        err = _confirm_stale_error(db, user, o, px) or _confirm_risk_error(db, user, o, now, px)
        if err is None and last and px and (o.order_type or 'market') != 'limit':
            c3 = _lc3()
            if bool(c3.get('smc_recheck_rr_at_placement', True)):
                why_rr = _smc_rr_now_why(o.side, px, o.stop, o.target, c3,
                                         check_rr=bool(_sd.get('smc_enforce_min_rr', c3.get('smc_enforce_min_rr', True))))
                if why_rr:
                    return JSONResponse({'error': f"Not placed: {why_rr.rstrip('.')}."}, status_code=409)
        if err is None and now and now['qty'] < fit.get('qty', checked[0]):
            fit.update(now)
        return err

    def _over_position_limit():
        """The account gate's 'max concurrent positions' message when this book's confirmed / working / open
        positions (this ticket included) are over the limit, else None."""
        from radar.utils import load_config as _lc
        from ..order_engine import _APP_SOURCES, _book
        sd = user_settings(user.settings.data if user.settings else None)
        n_max = int(sd.get('max_concurrent_positions', _lc().get('max_concurrent_positions', 0)) or 0)
        if n_max <= 0:
            return None
        bmode, bsim = _book(user, o.mode)
        held = db.query(Order).filter(Order.user_id == user.id, Order.sim == bsim, Order.mode == bmode,
                                      Order.source.in_(_APP_SOURCES), Order.status.in_(('open', 'pending'))).count()
        return f'max concurrent positions ({n_max})' if held > n_max else None

    checked = (o.qty, o.stop, o.entry, o.order_type)   # what every check below is made on
    lost, seen = {}, {}
    fit = {}                                           # {qty, ref}: an SMC ticket reduced to the risk limit
    note_before, margin_before = o.note, o.margin_used

    def _reply() -> dict:
        out = o.public()
        if fit:
            out['notice'] = (f"{_bare(o.symbol)}: quantity reduced from {checked[0]} to {fit['qty']}. At "
                             f"{round(fit['ref'], 2)} the full quantity would have risked more than your limit of "
                             f"₹{round(fit['limit']):,} per SMC trade.")
        return out

    def already():
        # the reply when the claim is lost
        if lost.get('full'):
            return JSONResponse({'error': f"Not placed: {lost['full']}."}, status_code=409)
        if lost.get('edited'):
            return JSONResponse({'error': 'The ticket was changed while you confirmed it. Check its entry, quantity and '
                                 'stop, then confirm again.'}, status_code=409)
        if o.status == 'cancelled' and o.exit_reason == 'replaced':     # (_claim refreshed the row)
            # lost the race to the engine replacing this ORB ticket for a newer signal - not to another Confirm
            return JSONResponse({'error': 'Not placed: this ORB ticket was just replaced by a newer ticket for the same '
                                 'signal. Check the new ticket and confirm that one.'}, status_code=409)
        return JSONResponse({'error': 'This order was already confirmed.'}, status_code=409)

    def _signal_gone():
        """The signal must still stand, checked right before the claim: a provisional retest can be overturned
        by its official candle seconds after the ticket was prepared. A withdrawn signal cancels the ticket; an
        unreadable radar only refuses (try again in a moment)."""
        if o.source not in ('auto', 'auto_smc'):
            return None
        from ..order_engine import _manual_positions, _signal_still_valid, _fyers_held
        from ..watchpins import bare as _b
        if o.mode == 'live' and (_b(o.symbol) in _manual_positions(db, user) or _b(o.symbol) in _fyers_held(db, user)):
            # Owner's rule: never enter a stock the account holds by hand in FYERS - the two would net into one
            # broker position. The ticket is cancelled (re-confirming later could not change that).
            db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting').update(
                {'status': 'cancelled', 'closed_at': datetime.utcnow(),
                 'note': ((o.note or '') + ' [not placed: you hold this stock manually in FYERS]')[:255]},
                synchronize_session=False)
            db.commit()
            return JSONResponse({'error': 'Not placed: you hold this stock manually in FYERS, so the app does not '
                                 'trade it.'}, status_code=409)
        ok, why_sig = _signal_still_valid(db, user, o)
        if ok:
            # SMC: the ticket (as edited) re-checked at this moment's price - fresh price, stop/target sides and
            # net reward:risk >= the SMC minimum. Refused, not cancelled: confirm again or edit the ticket.
            from radar.utils import load_config as _lc2
            from ..order_engine import _smc_confirm_why
            why_rr = _smc_confirm_why(db, user, o, _lc2())
            if why_rr:
                return JSONResponse({'error': f'Not placed: {why_rr}.'}, status_code=409)
            return None
        if 'could not be checked' not in why_sig:
            db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting').update(
                {'status': 'cancelled', 'closed_at': datetime.utcnow(), 'exit_reason': 'withdrawn',
                 'note': ((o.note or '') + f' [signal withdrawn before confirmation: {why_sig}]')[:255]},
                synchronize_session=False)
            db.commit()
        return JSONResponse({'error': f'Not placed: {why_sig}.'}, status_code=409)
    # The same account checks the engine applies to its own entries: a ticket prepared before a stop, a loss
    # limit breach or a full book must not be fired after it.
    from radar.utils import load_config
    from ..order_engine import _account_gate, _price_map, _trading_capital
    _cfg = load_config()
    _sd = user_settings(user.settings.data if user.settings else None)
    if o.source == 'auto' and not getattr(user, 'sim_enabled', 0):
        # An ORB ticket is a new ENTRY: none after the user's new-trade cutoff (default 14:30). It used to be
        # confirmable until the square-off and was then cancelled ~30 s later by the cutoff sweep.
        from ..order_engine import _orb_entry_cutoff_on, _trading_times
        from radar.utils import now_ist as _now
        if _orb_entry_cutoff_on(_cfg) and _now().strftime('%H:%M') >= _trading_times(_sd, _cfg)[0]:
            return JSONResponse({'error': 'Not placed: past your new-trade cutoff '
                                 f'({_trading_times(_sd, _cfg)[0]}); no new ORB entries today.'}, status_code=409)
        from ..order_engine import _in_no_entry_window
        if _in_no_entry_window(_sd, _cfg, sim=False):
            return JSONResponse({'error': 'Not placed: inside your midday no-entry window for ORB '
                                 f"({_sd.get('orb_no_entry_start', _cfg.get('orb_no_entry_start'))} to "
                                 f"{_sd.get('orb_no_entry_end', _cfg.get('orb_no_entry_end'))}); confirm it after the "
                                 'window if the signal still stands.'}, status_code=409)
    # for_confirm: tickets still waiting for a Confirm (this one included) use no position slot and are not
    # trades of the day here - only what is already confirmed, working or open does. Otherwise the ticket being
    # confirmed would count against itself and, with a limit of N, N waiting tickets could never be confirmed.
    blocked, why, _ = _account_gate(db, user, _sd, _cfg,
                                    _trading_capital(db, user, _sd, _cfg, for_loss_limit=True),
                                    _price_map(db, user), for_confirm=True, mode=o.mode)
    if blocked:
        return JSONResponse({'error': f'Not placed: {why}.'}, status_code=409)
    if o.mode == 'live':
        from ..broker_orders import BrokerUncertain, OrderError, place_live_order
        from ..order_engine import _fy_symbol, _live_creds
        if not o.stop:
            return JSONResponse({'error': 'A live order needs a protective stop.'}, status_code=400)
        app_id, token = _live_creds(db, user)
        if not (app_id and token):
            return JSONResponse({'error': 'Log in to your broker for today to fire this live order.',
                                 'need_login': True}, status_code=403)
        if o.source == 'auto_smc':           # sized first, so funds and margin are asked for what will be sent
            err = (_sized()
                   or _revalidate_live_confirm(db, user, o, app_id, token, **({'qty': fit['qty']} if fit else {})))
        else:
            err = _revalidate_live_confirm(db, user, o, app_id, token) or _confirm_risk_error(db, user, o)
        if err is not None:          # stale ticket / funds / cap / the risk of an edited ticket at this moment's price
            return err
        gone = _signal_gone()
        if gone is None and o.source == 'auto_smc':
            # Measured once more, right before the claim: the calls above can take seconds and the price moves
            # meanwhile. (The margin was asked for a quantity at least this large.)
            gone = _sized(last=True)
        if gone is not None:
            return gone
        if not _claim():
            return already()
        try:
            o.broker_order_id = place_live_order(app_id, token,
                                                 symbol=_fy_symbol(o.symbol), side=o.side, qty=o.qty,
                                                 entry=o.entry, stop=o.stop, target=o.target,
                                                 order_type=o.order_type or 'market', bracket=False,
                                                 order_tag=f'rr{o.id}')
        except BrokerUncertain:
            # No reply: the order may exist. Stay pending; the engine matches it by tag or releases it.
            o.note = _with_mark(o.note, ' [LIVE UNCONFIRMED]')
            db.commit()
            return _reply()
        except OrderError as e:
            o.status = 'awaiting'            # definitely not placed: hand the ticket back for another try
            o.note = note_before
            for k, v in handed_back().items():
                setattr(o, k, v)
            db.commit()
            return JSONResponse({'error': 'Broker rejected the order: ' + str(e)}, status_code=400)
    else:
        if o.source == 'auto_smc':
            # Paper mirrors live for an SMC ticket (owner 2026-12-19): the same price checks the live branch makes
            # before the broker is asked - stale stop / target, and the risk at the live price (O1) - with the same
            # replies; the ticket stays awaiting. (Funds / margin are broker-side and have no paper counterpart.)
            if not o.stop:
                return JSONResponse({'error': 'An SMC ticket needs a protective stop.'}, status_code=400)
            err = _sized()
            if err is not None:
                return err
        gone = _signal_gone()
        if gone is None and o.source == 'auto_smc':
            # Measured once more, right before the claim: the calls above can take seconds and the price moves
            # meanwhile. (The margin was asked for a quantity at least this large.)
            gone = _sized(last=True)
        if gone is not None:
            return gone
        if not _claim():
            return already()
    o.note = _with_mark(o.note, _CONFIRMED_MARK)
    db.commit()
    return _reply()


@router.post('/orders/{oid}/skip')
@_logged('skip')
async def skip_order(oid: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """SEMI mode: the user declines an `awaiting` order -> cancel it (it was never placed)."""
    from datetime import datetime
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status != 'awaiting':
        return JSONResponse({'error': 'This order is not awaiting confirmation.'}, status_code=400)
    n = db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting').update(
        {'status': 'cancelled', 'closed_at': datetime.utcnow(), 'exit_reason': 'skipped',
         'note': ((o.note or '') + ' [SKIPPED]')[:255]},
        synchronize_session=False)
    db.commit()
    db.refresh(o)
    if n != 1:                           # a Confirm claimed it first: it is not skipped
        return JSONResponse({'error': 'This order was already confirmed.'}, status_code=409)
    return o.public()


def _live_creds(db: Session, user: User):
    """(app_id, token) for the user's own broker when connected + fresh today, else (None, None)."""
    from .. import scanners
    from ..crypto import decrypt
    own = scanners._own_broker(db, user)
    if not own or not own.token_enc or not scanners._token_is_fresh_today(own):
        return None, None
    return own.app_id, decrypt(own.token_enc)


def _modify_live_leg(db: Session, user: User, o: Order, *, kind: str, price: float):
    """Move the real broker protective leg for a LIVE, filled order before persisting the edit. Returns an
    error JSONResponse if the broker rejects it (so the DB never drifts from the broker), else None.
    A paper order, or a live order whose leg isn't placed yet (still working), needs no broker call."""
    leg_id = o.stop_order_id if kind == 'stop' else o.target_order_id
    if o.mode != 'live' or o.status != 'open' or not leg_id:
        return None
    from ..broker_orders import modify_live_order, OrderError
    from ..order_engine import _fy_symbol
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return JSONResponse({'error': 'Broker not connected — reconnect to edit a live order.'},
                            status_code=400)
    try:
        if kind == 'stop':
            # Use the stop's ACTUAL type at the broker: FYERS turns our SL-M into an SL-Limit (type 4), which needs
            # both prices; a triggered stop is a plain limit and is no longer a stop to move.
            from ..broker_orders import fetch_orderbook, modify_stop_leg, LegNotAStop
            row = fetch_orderbook(app_id, token).get(str(leg_id))
            try:
                modify_stop_leg(app_id, token, leg_id, row=row, trigger=price, symbol=_fy_symbol(o.symbol))
            except LegNotAStop:
                return JSONResponse({'error': 'The stop has already triggered (or is not working) at the broker, so '
                                     'it cannot be moved.'}, status_code=409)
        else:
            modify_live_order(app_id, token, leg_id, order_type=1, limit_price=price, symbol=_fy_symbol(o.symbol))
    except OrderError as e:
        return JSONResponse({'error': f'Broker rejected the {kind} change: {e}'}, status_code=400)
    return None


@router.get('/stop-suggestion')
def stop_suggestion(symbol: str, side: str = 'LONG', entry: float | None = None,
                    user: User = Depends(require_user), db: Session = Depends(get_db)):
    """The platform's default stop for a hand-entered order (the same rule one book uses for positions placed in FYERS:
    0.5 x the stock's 14-day daily ATR from the entry, on the losing side; 1% when the ATR is unknown). Read-only,
    no broker call. The form recomputes it as the entry changes, from `pct`, and stops once the user edits the stop."""
    from ..order_engine import _daily_atr_pct, _default_stop
    side = 'SHORT' if str(side).upper() == 'SHORT' else 'LONG'
    atr = _daily_atr_pct(db, symbol)
    pct = round(0.5 * atr, 4) if atr else 1.0
    out = {'symbol': _bare(symbol), 'side': side, 'pct': pct, 'atr_pct': round(atr, 4) if atr else None,
           'how': f'0.5 x daily ATR ({atr:.2f}%)' if atr else 'ATR unknown: 1%'}
    if entry and entry > 0:
        out['stop'], _ = _default_stop(db, symbol, side, float(entry))
    return out


@router.get('/model/picks')
def model_picks(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Our model's picks for today (9:20) and how its last finished day went (server/model_view.py). Display only."""
    from .. import model_view
    return model_view.picks(db)


@router.get('/broker/health')
def broker_health_status(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Circuit state of the user's broker app for the UI banner (#12): none (no broker) / closed /
    degraded / open (+retry_in). Read-only, no broker call."""
    from .. import scanners
    from ..broker_orders import broker_health
    own = scanners._own_broker(db, user)
    if not own:
        return {'state': 'none'}
    return broker_health(own.app_id)


def _check_level_side(db: Session, user: User, o: Order, kind: str, level: float):
    """A stop must sit on the LOSING side of the price it is measured against, a target on the WINNING side.

    For an OPEN position that price is the CURRENT MARKET PRICE, not the entry:
      * a stop already through the market (a long's stop above the last price) is not a stop at all - it is
        an immediate exit. Paper used to book that exit AT THE STOP PRICE, better than any real fill
        (TITAN 2026-12-10: stop moved to 4830 with the price at 4812, booked at 4827.59). It is refused, and
        the user is pointed to Close, which exits at the market;
      * a stop may be moved PAST the entry once the trade is in profit (a long's stop above its entry but
        below the market) - that is how a profit is locked in, and the old entry-based check blocked it.
    For a working (unfilled) order, or when no live price is available, the entry is the reference.
    Returns an error response, or None when the level is acceptable."""
    from ..order_engine import _price_map
    ref, what = None, ''
    if o.status == 'open':
        try:
            ref = _price_map(db, user).get(_bare(o.symbol))
        except Exception:
            ref = None
        what = 'current price'
    if not ref and o.status == 'open' and o.mode != 'live':
        # No live price (feed gap): we cannot tell whether the new level has already been passed, and a
        # paper position would then be booked at that level - better than any real fill. Refuse rather
        # than guess. (A LIVE order is safe either way: the broker itself rejects a stop through the market.)
        return JSONResponse({'error': f'There is no live price for {_bare(o.symbol)} right now (the feed is down, or '
                             f"this stock is not in today's scan), so the {kind} cannot be checked against the "
                             'market. Use Close to exit.'}, status_code=409)
    if not ref:
        ref = o.fill_price if o.fill_price is not None else o.entry
        what = 'entry'
    if ref is None:
        return None
    long = o.side == 'LONG'
    want_below = (kind == 'stop') == long            # long stop / short target sit BELOW the reference
    if (level >= ref) if want_below else (level <= ref):
        side_word = 'below' if want_below else 'above'
        hint = ''
        if kind == 'stop' and what == 'current price':
            hint = ' The price has already passed that level, so it would exit at once - use Close to exit at the market.'
        elif kind == 'target' and what == 'current price':
            hint = ' The price is already beyond that level - use Close to take the profit at the market.'
        return JSONResponse({'error': f"A {o.side} {kind} must be {side_word} the {what} ({round(float(ref), 2)}).{hint}"},
                            status_code=400)
    return None


@router.post('/orders/{oid}/target')
@_logged('edit')
async def update_target(oid: int, request: Request, user: User = Depends(require_user),
                        db: Session = Depends(get_db)):
    """Change the target (take-profit) of an open position or a working order. The auto-exit uses the
    new target on its next check. Does NOT close the position — that's /close (which exits at CMP)."""
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status not in ('open', 'pending'):
        return JSONResponse({'error': 'Only an open position or a working order can have its target '
                             'changed.'}, status_code=400)
    b = await request.json()
    try:
        target = float(b.get('target'))
    except (TypeError, ValueError):
        return JSONResponse({'error': 'Target must be a number.'}, status_code=400)
    if target <= 0:
        return JSONResponse({'error': 'Target must be greater than zero.'}, status_code=400)
    err = _check_level_side(db, user, o, 'target', target)
    if err is not None:
        return err
    err = _modify_live_leg(db, user, o, kind='target', price=target)   # move the real broker leg first
    if err is not None:
        return err
    o.target = target
    o.target_locked = 1   # a manual edit wins — the SMC dynamic-target re-aim must not overwrite it
    db.commit()
    return o.public()


def _modify_working_entry(db: Session, user: User, o: Order, *, entry: float | None = None, qty: int | None = None):
    """A LIVE working entry order lives at FYERS: its price or size is changed THERE first, and only then on the row
    (a row that says 9 while FYERS works 3 would get stops sized for shares that are not held). A paper order, or a
    live one not sent yet, needs no broker call. Returns an error response, or None when done / not needed."""
    if o.mode != 'live' or o.status != 'pending':
        return None
    if not o.broker_order_id:
        # Never "not sent yet": a Confirm in flight, or an order FYERS has not acknowledged. It may exist at the old
        # size - changing only the row would leave the two disagreeing.
        return JSONResponse({'error': 'This order is still being confirmed with FYERS. Try again in a moment.'},
                            status_code=409)
    if (o.order_type or 'limit') != 'limit':
        return JSONResponse({'error': 'This is a market order that is already at the exchange; it cannot be changed. '
                             'Cancel it if it has not filled.'}, status_code=400)
    from ..broker_orders import OrderError, modify_live_order
    from ..order_engine import _fy_symbol
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return JSONResponse({'error': 'Log in to your broker for today to change this live order.',
                             'need_login': True}, status_code=403)
    try:
        modify_live_order(app_id, token, o.broker_order_id, order_type=1, limit_price=entry, qty=qty,
                          symbol=_fy_symbol(o.symbol))
    except OrderError as e:
        return JSONResponse({'error': f'FYERS did not confirm the change ({e}). It was not saved here; check the '
                             'order in Working orders (and in the FYERS app) before trying again.'}, status_code=400)
    return None


_EDITED = '[EDITED]'


def _risk_limit(db: Session, user: User, o: Order):
    """(limit in rupees | None when it cannot be worked out, risk_pct, intraday capital | None) for this order: the
    user's risk per trade on today's intraday capital - SMC tickets with their own, smaller, percentage. A risk_pct of
    0 means no rule is set."""
    from radar.utils import load_config
    from ..order_engine import _effective_capital, _smc_risk_pct, _trading_capital
    try:
        cfg = load_config()
        sdata = user_settings(user.settings.data if user.settings else None)
        risk_pct = (float(_smc_risk_pct(sdata, cfg) or 0) if o.source == 'auto_smc'
                    else float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0))
    except Exception:
        return None, None, None
    if not risk_pct:
        return None, 0.0, None
    try:
        intraday = _trading_capital(db, user, sdata, cfg)
        if not intraday:
            return None, risk_pct, None
        intraday = float(_effective_capital(db, user, float(intraday), sdata, cfg))
        return intraday * risk_pct / 100, risk_pct, intraday
    except Exception:
        return None, risk_pct, None


def _confirm_risk_error(db: Session, user: User, o: Order, fit: dict | None = None, px=_READ):
    """The risk ceiling AT CONFIRM for a live ticket the user has edited (and for any paper SMC ticket, which mirrors
    live). Edit-time checks measure against the price
    of that moment; a market order fills at the price of THIS moment. So, whatever was edited and in whatever order,
    what is about to be sent is measured once more: a market ticket from the current price (its entry when there is
    no live price), a limit ticket from its limit price. An untouched SMC ticket (a MARKET entry sized from its plan
    price) is measured the same way (final review O1); other untouched engine tickets are not affected.

    `fit` (owner 2026-12-20): an untouched SMC ticket is sized right up to the limit, so any move away from the stop
    put it over and Confirm was refused. Given a dict, such a ticket is not refused: {qty, ref, limit} is filled in
    with the largest quantity that stays within the limit at this price, and Confirm sends that. It only ever goes
    down, and a ticket the owner has edited keeps its own quantity (refused as before)."""
    smc = o.source == 'auto_smc' and (o.order_type or 'market') != 'limit'
    if (_EDITED not in (o.note or '') and not smc) or o.stop is None:
        return None
    from ..order_engine import _price_map
    ref = o.entry
    if (o.order_type or 'market') != 'limit':
        try:
            cmp_ = _price_map(db, user).get(_bare(o.symbol)) if px is _READ else px
        except Exception:
            cmp_ = None
        if not cmp_ and smc and _EDITED not in (o.note or ''):
            cmp_ = o.entry               # an untouched SMC ticket with no live price: its own (fresh) plan price
        if not cmp_:
            # Never measured from the row's entry: after edits that may be a price from another moment (even one
            # next to the stop), and a market order fills wherever the price is now.
            return JSONResponse({'error': 'There is no live price for this stock right now, so this edited market '
                                 'ticket was not fired. Set your own entry (a limit order) or try again in a moment.'},
                                status_code=409)
        ref = float(cmp_)
    if ref is None:
        return None
    limit, risk_pct, _ = _risk_limit(db, user, o)
    if risk_pct == 0:
        return None
    if limit is None:
        return JSONResponse({'error': 'Your risk limit could not be worked out just now, so this edited ticket was not '
                             'fired. Try again in a moment.'}, status_code=409)
    risk = abs(ref - o.stop) * int(o.qty or 0)
    if risk > limit + 1e-6:
        if fit is not None and smc and _EDITED not in (o.note or ''):
            per = abs(ref - o.stop)
            qty = int((limit + 1e-6) / per)
            while qty > 0 and per * qty > limit + 1e-6:
                qty -= 1                     # float rounding can never leave it one share over
            if qty >= 1:
                fit.update(qty=qty, ref=ref, limit=limit)
                return None
        return JSONResponse({'error': f'Not placed: at {round(ref, 2)} this ticket would risk ₹{round(risk):,} — over '
                             f'your limit of ₹{round(limit):,}. Lower the quantity or tighten the stop, then confirm '
                             'again.'}, status_code=400)
    return None


def _write_ticket(db: Session, o: Order, vals: dict):
    """Save an edit to a ticket ONLY while it is still awaiting Confirm (one conditional UPDATE). A Confirm that won
    the race - on this pod or the other - has already sent the order to the broker at the old size: writing the edit
    then would leave the row disagreeing with FYERS (stops sized for shares that are not held)."""
    if _EDITED not in (o.note or ''):
        # Marks a ticket the user has changed: Confirm then re-measures its risk at the price it would really fill at
        # (_confirm_risk_error) - the one check no sequence of edits can get around.
        vals = {**vals, 'note': (o.note or '')[:255 - len(_EDITED) - 1] + ' ' + _EDITED}   # the marker is never cut off
    n = (db.query(Order).filter(Order.id == o.id, Order.status == 'awaiting')
         .update(vals, synchronize_session=False))
    db.commit()
    db.refresh(o)
    if n != 1:
        return JSONResponse({'error': 'This ticket was confirmed, skipped or withdrawn in the meantime, so it was not '
                             'changed.'}, status_code=409)
    return o.public()


def _ticket_edit_error(db: Session, user: User, o: Order, *, qty: int, stop: float | None,
                       entry: float | None = None, strict: bool = False):
    """Editing the quantity or stop of a semi ticket BEFORE Confirm (owner 2026-12-18). Two rules, or None when fine:

      * the stop must not already be through the current price - Confirm would refuse the ticket as stale;
      * the edit must not take the trade's risk (entry to stop x quantity) over the user's risk-per-trade limit - the
        same ceiling the manual order form enforces. An edit that does not raise the ticket's risk is always allowed
        (so a ticket can always be made smaller or tighter, also when the limit cannot be worked out)."""
    from ..order_engine import _cap_qty, _price_map
    qty = int(qty or 0)
    try:
        cmp_ = _price_map(db, user).get(_bare(o.symbol))
    except Exception:
        cmp_ = None
    if cmp_ and stop is not None and ((o.side == 'LONG' and stop >= cmp_) or (o.side == 'SHORT' and stop <= cmp_)):
        return JSONResponse({'error': f"The price ({round(float(cmp_), 2)}) is already through that stop, so the order "
                             'could not go ahead with it. Choose a stop on the other side of the current price'
                             + (', or skip the ticket.' if o.status == 'awaiting' else ', or cancel the order.')},
                            status_code=400)
    # Where the risk is measured from. A LIMIT order fills at its own price (the new one, when that is what is being
    # edited). A MARKET ticket fills at whatever the price is when Confirm is tapped, so its risk is measured from
    # the current price when there is one - not from the level the signal was prepared at.
    # A live MARKET ticket is measured from whichever of the current price and the signal's level is FARTHER from the
    # stop: the price can come back before Confirm is tapped, so a quantity sized while it sat next to the stop must
    # not be allowed (review 2026-12-18). Paper fills at the entry whatever the type, so paper uses the entry.
    market_ticket = (o.status == 'awaiting' and o.mode == 'live' and (o.order_type or 'market') != 'limit'
                     and entry is None)
    old_ref = o.entry
    if market_ticket and cmp_ and o.entry is not None:
        old_ref = max(float(cmp_), o.entry) if o.side == 'LONG' else min(float(cmp_), o.entry)
    elif market_ticket and cmp_:
        old_ref = float(cmp_)
    entry = old_ref if entry is None else entry
    if stop is None or entry is None:
        if qty > int(o.qty or 0):                        # no stop to measure a risk from: never a larger order
            return JSONResponse({'error': 'This order has no stop, so its quantity cannot be raised. Set a stop first.'},
                                status_code=400)
        return None
    new_risk = abs(entry - stop) * qty
    old_risk = abs(old_ref - o.stop) * (o.qty or 0) if (o.stop is not None and old_ref is not None) else None
    if not strict and old_risk is not None and new_risk <= old_risk + 1e-6:
        return None                                      # not a larger risk than before: always allowed
    limit, risk_pct, intraday = _risk_limit(db, user, o)
    if risk_pct == 0:
        return None                                      # no risk-per-trade rule is set: nothing to enforce here
    if limit is not None and o.source in ('auto', 'auto_smc') and qty > int(o.qty or 0):
        # the per-position size cap of the AUTO entries (a manual order's size limit is FYERS's margin)
        from radar.utils import load_config
        cfg = load_config()
        if _cap_qty(qty, entry, intraday, cfg) < qty:
            return JSONResponse({'error': f'This position (₹{round(entry * qty):,}) is larger than one position '
                                 f'may be: {cfg.get("max_position_notional_mult", 1.0)}× your intraday capital '
                                 f'₹{round(intraday):,}. Lower the quantity.'}, status_code=400)
    if limit is None:
        return JSONResponse({'error': 'Your risk limit could not be worked out just now, so the order can only be made '
                             'smaller or its stop tighter. Try again in a moment.'}, status_code=409)
    if new_risk > limit + 1e-6:
        return JSONResponse({'error': f'That would risk ₹{round(new_risk):,} — over your limit of ₹{round(limit):,} '
                             f'({risk_pct}% of your intraday capital{" for SMC trades" if o.source == "auto_smc" else ""}). Lower the '
                             'quantity or tighten the stop.'},
                            status_code=400)
    return None


@router.post('/orders/{oid}/stop')
@_logged('edit')
async def update_stop(oid: int, request: Request, user: User = Depends(require_user),
                      db: Session = Depends(get_db)):
    """Change the stop of an open position or working order. The auto-exit uses the new stop on its
    next check. `init_stop` (for R measurement) is unchanged. Does NOT close the position."""
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status not in ('open', 'pending', 'awaiting'):
        return JSONResponse({'error': 'Only an open position, a working order or a ticket awaiting your confirmation '
                             'can have its stop changed.'}, status_code=400)
    b = await request.json()
    try:
        stop = float(b.get('stop'))
    except (TypeError, ValueError):
        return JSONResponse({'error': 'Stop must be a number.'}, status_code=400)
    if stop <= 0:
        return JSONResponse({'error': 'Stop must be greater than zero.'}, status_code=400)
    err = _check_level_side(db, user, o, 'stop', stop)
    if err is not None:
        return err
    if o.status == 'awaiting':
        err = _ticket_edit_error(db, user, o, qty=o.qty, stop=stop)
        if err is not None:
            return err
        return _write_ticket(db, o, {'stop': stop})
    if o.status == 'pending':        # a working order's stop is placed at the fill: the same risk ceiling applies
        err = _ticket_edit_error(db, user, o, qty=o.qty, stop=stop)
        if err is not None:
            return err
    err = _modify_live_leg(db, user, o, kind='stop', price=stop)   # move the real broker leg first
    if err is not None:
        return err
    o.stop = stop
    db.commit()
    return o.public()


@router.post('/orders/{oid}/entry')
@_logged('edit')
async def update_entry(oid: int, request: Request, user: User = Depends(require_user),
                       db: Session = Depends(get_db)):
    """Change the limit ENTRY of a WORKING (pending) order before it fills. A filled position's entry is
    its fill price and can't be edited. Keeps the stop/target on the correct side of the new entry."""
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status not in ('pending', 'awaiting'):
        return JSONResponse({'error': "Only a working (unfilled) order or a ticket awaiting your confirmation can have "
                             "its entry changed — a filled position's entry is the fill price."}, status_code=400)
    b = await request.json()
    if o.status == 'awaiting' and b.get('market') and o.mode != 'live':
        return JSONResponse({'error': 'A paper ticket is always filled at its entry price; there is no market order to '
                             'switch to.'}, status_code=400)
    if o.status == 'awaiting' and b.get('market') and (o.order_type or 'market') != 'limit':
        return o.public()                                # already a market ticket: nothing to change
    if b.get('market') and o.source == 'auto':
        from radar.utils import load_config as _lc
        from ..order_engine import _orb_limit_rules
        if _orb_limit_rules(_lc()):
            # Owner's rule (2026-12-19): an ORB entry is a LIMIT at the opening-range edge, never chased at the market.
            return JSONResponse({'error': 'An ORB ticket is a limit order at the opening-range edge and is never sent '
                                 'at the market. You can set another limit price instead.'}, status_code=400)
    if o.status == 'awaiting' and b.get('market'):
        # Back to "Confirm sends a market order". The ticket's size may have been set against the limit price, so
        # the risk is re-measured from the CURRENT price (where a market order fills) and must fit the limit - else
        # a small-risk limit ticket could be enlarged and then fired at the market with many times the risk.
        from ..order_engine import _price_map
        try:
            cmp_ = _price_map(db, user).get(_bare(o.symbol))
        except Exception:
            cmp_ = None
        if not cmp_:
            return JSONResponse({'error': 'There is no live price for this stock right now, so the ticket cannot be '
                                 'switched to a market order. Try again in a moment.'}, status_code=409)
        err = _ticket_edit_error(db, user, o, qty=o.qty, stop=o.stop, entry=float(cmp_), strict=True)
        if err is not None:
            return err
        return _write_ticket(db, o, {'order_type': 'market', 'entry': float(cmp_)})
    try:
        entry = float(b.get('entry'))
    except (TypeError, ValueError):
        return JSONResponse({'error': 'Entry must be a number.'}, status_code=400)
    if entry <= 0:
        return JSONResponse({'error': 'Entry must be greater than zero.'}, status_code=400)
    if o.mode == 'live':
        # FYERS gets the price rounded to the stock's tick: validate (and keep) THAT price, so a limit a hair above
        # the stop cannot round to the stop's side.
        try:
            from ..broker_orders import _tick
            from ..order_engine import _fy_symbol
            entry = float(_tick(entry, _fy_symbol(o.symbol)))
        except Exception:
            pass
    if o.stop is not None:
        if o.side == 'LONG' and entry <= o.stop:
            return JSONResponse({'error': f'A LONG entry must be above the stop ({o.stop}).'}, status_code=400)
        if o.side == 'SHORT' and entry >= o.stop:
            return JSONResponse({'error': f'A SHORT entry must be below the stop ({o.stop}).'}, status_code=400)
    if o.target is not None:
        if o.side == 'LONG' and entry >= o.target:
            return JSONResponse({'error': f'A LONG entry must be below the target ({o.target}).'}, status_code=400)
        if o.side == 'SHORT' and entry <= o.target:
            return JSONResponse({'error': f'A SHORT entry must be above the target ({o.target}).'}, status_code=400)
    if o.status == 'awaiting':
        # The ticket becomes a LIMIT order at this price: Confirm then places it at FYERS as a working limit order
        # (it fills at this price or better, or waits), instead of a market order at whatever the price is.
        err = _ticket_edit_error(db, user, o, qty=o.qty, stop=o.stop, entry=entry)
        if err is not None:
            return err
        return _write_ticket(db, o, {'entry': entry, 'order_type': 'limit'})
    err = _ticket_edit_error(db, user, o, qty=o.qty, stop=o.stop, entry=entry) or \
        _modify_working_entry(db, user, o, entry=entry)
    if err is not None:
        return err
    o.entry = entry
    db.commit()
    return o.public()


@router.post('/orders/{oid}/qty')
@_logged('edit')
async def update_qty(oid: int, request: Request, user: User = Depends(require_user),
                     db: Session = Depends(get_db)):
    """Change the QUANTITY of a WORKING (pending) order before it fills. A filled position's size can't
    be edited here (that would be a partial close / add-on)."""
    o = db.query(Order).filter_by(id=oid, user_id=user.id).first()
    if o is None:
        return JSONResponse({'error': 'Order not found.'}, status_code=404)
    if o.status not in ('pending', 'awaiting'):
        return JSONResponse({'error': 'Only a working (unfilled) order or a ticket awaiting your confirmation can '
                             'have its quantity changed.'}, status_code=400)
    b = await request.json()
    try:
        qty = int(b.get('qty'))
    except (TypeError, ValueError):
        return JSONResponse({'error': 'Quantity must be a whole number.'}, status_code=400)
    if qty < 1:
        return JSONResponse({'error': 'Quantity must be at least 1.'}, status_code=400)
    if o.status == 'awaiting':
        err = _ticket_edit_error(db, user, o, qty=qty, stop=o.stop)
        if err is not None:
            return err
        # the margin it was prepared with, scaled to the new size (Confirm checks the real figure with FYERS)
        vals = {'qty': qty}
        if o.margin_used and o.qty:
            vals['margin_used'] = round(o.margin_used * qty / o.qty, 2)
        return _write_ticket(db, o, vals)
    err = _ticket_edit_error(db, user, o, qty=qty, stop=o.stop) or _modify_working_entry(db, user, o, qty=qty)
    if err is not None:
        return err
    if o.margin_used and o.qty:
        o.margin_used = round(o.margin_used * qty / o.qty, 2)
    o.qty = qty
    db.commit()
    return o.public()


@router.post('/orders/{oid}/cancel')
@_logged('cancel')
async def cancel_order(oid: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    o = db.query(Order).filter_by(id=oid, user_id=user.id, status='pending').first()
    if o is None:
        return JSONResponse({'error': 'No working order to cancel (it may already be filled or '
                             'closed).'}, status_code=404)
    if o.mode == 'live' and o.broker_order_id:
        from ..broker_orders import OrderError, cancel_live_order, fetch_orderbook
        from ..order_engine import _live_creds, _resolve_entry
        app_id, token = _live_creds(db, user)
        if not (app_id and token):
            return JSONResponse({'error': 'Log in to your broker for today to cancel this live order.',
                                 'need_login': True}, status_code=403)
        err = None
        try:
            cancel_live_order(app_id, token, o.broker_order_id)
        except OrderError as e:
            err = e
        # The order book decides what really happened (cancelled, part-filled, or filled before the cancel).
        try:
            info = fetch_orderbook(app_id, token).get(o.broker_order_id)
        except OrderError:
            info = None
        db.refresh(o)      # the engine may have changed the row (size, status) during the FYERS calls above
        if o.status != 'pending':
            if o.status == 'open':
                return JSONResponse({'error': f'The order had already filled ({o.qty} shares). It is now an '
                                     'open position; use Close to exit it.'}, status_code=409)
            return o.public()
        if info and _resolve_entry(o, info):
            db.commit()
            if o.status == 'open':
                return JSONResponse({'error': f'The order had already filled ({o.qty} shares). It is now an '
                                     'open position; use Close to exit it.'}, status_code=409)
            return o.public()
        if err is not None:
            return JSONResponse({'error': 'Broker rejected the cancel: ' + str(err)}, status_code=400)
        return o.public()   # cancel accepted, not yet reflected: the engine marks it cancelled shortly
    if o.mode == 'live':
        return JSONResponse({'error': 'This order is still being confirmed with the broker. Try again in '
                             'a few seconds.'}, status_code=409)
    o.status = 'cancelled'
    o.closed_at = datetime.utcnow()
    db.commit()
    return o.public()


@router.get('/orders')
def list_orders(user: User = Depends(require_user), db: Session = Depends(get_db),
                q: str = '', status: str = '', side: str = '', mode: str = '', sort: str = 'time',
                page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    seed_demo_orders(db, user)
    query = _scope(db.query(Order).filter_by(user_id=user.id), user, mode)
    if q:
        query = query.filter(Order.symbol.ilike(f'%{q}%'))
    if status:
        query = query.filter(Order.status == status)
    if side:
        query = query.filter(Order.side == side.upper())
    query = apply_sort(query, sort, _ORDERS_SORT, 'time')
    total, items = _paginate(query, page, page_size)
    if status == 'awaiting':
        from ..order_engine import _price_map
        rows = _ticket_items(db, user, items, _price_map(db, user), mode)
    else:
        from .. import lessons
        rows = lessons.on_history(db, user, items, [o.public() for o in items], mode)
    return {'items': rows, 'total': total, 'page': page, 'page_size': page_size}


def _ticket_items(db: Session, user: User, tickets: list, pm: dict, mode: str) -> list:
    """Tickets waiting for Confirm, each with how often such a target is really reached and whether it is too big."""
    from ..lessons import on_rows
    return on_rows(db, user, [o.public(last_price=pm.get(_bare(o.symbol))) for o in tickets], 'awaiting', mode)


@router.get('/positions')
def positions(user: User = Depends(require_user), db: Session = Depends(get_db), mode: str = ''):
    """Filled, open positions with self-updating (unrealised) P&L from the feed — scoped to the
    selected context (paper / live / simulation)."""
    from ..order_engine import _price_map
    pm = _price_map(db, user)
    open_orders = (_scope(db.query(Order).filter_by(user_id=user.id, status='open'), user, mode)
                   .order_by(Order.created_at.desc()).all())
    from ..lessons import on_rows
    items = on_rows(db, user, [o.public(last_price=pm.get(_bare(o.symbol))) for o in open_orders], 'open', mode)
    running = round(sum((i['unrealized'] or 0) for i in items), 2)
    return {'items': items, 'total': len(items), 'running_pnl': running}


@router.get('/working-orders')
def working_orders(user: User = Depends(require_user), db: Session = Depends(get_db), mode: str = ''):
    """Working (pending, not-yet-filled) orders — cancellable, scoped to the selected context."""
    rows = (_scope(db.query(Order).filter_by(user_id=user.id, status='pending'), user, mode)
            .order_by(Order.created_at.desc()).all())
    from ..order_engine import _price_map
    pm = _price_map(db, user)   # live CMP so the UI can show price vs entry on an unfilled order
    from ..lessons import on_rows
    items = on_rows(db, user, [o.public(last_price=pm.get(_bare(o.symbol))) for o in rows] + _fyers_working(db, user, mode, pm), 'working', mode)
    return {'items': items, 'total': len(items)}


def _fyers_working(db: Session, user: User, mode: str, pm: dict) -> list:
    """One book (2026-12-16): the user's own unfilled intraday orders placed directly in FYERS, as the engine last
    saw them (no row of ours until they fill; changed through /api/fyers-orders). Live book only."""
    if user.sim_enabled or getattr(user, 'trading_mode', 'paper') != 'live' or (mode and mode != 'live'):
        return []
    try:
        from ..broker_orders import manual_working
        from ..order_engine import _one_book
        if not _one_book(user):
            return []
        from .fyers_orders import working_items
        return [{**i, 'ltp': pm.get(_bare(i.get('symbol') or ''))} for i in working_items(db, user, manual_working(user.id))]
    except Exception:
        return []


def notify_snapshot(db: Session, user: User) -> dict:
    """Today's orders of the user's own trading mode, as the few fields a browser notification needs (new ticket
    awaiting Confirm, fill, close). One small query; the page works out what changed between two reads."""
    from datetime import timezone
    from radar.utils import now_ist
    start = now_ist().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    mode = 'live' if user.trading_mode == 'live' else 'paper'
    rows = (_scope(db.query(Order).filter(Order.user_id == user.id, Order.created_at >= start), user, mode)
            .order_by(Order.id.desc()).limit(200).all())
    # `ctx`: which set of orders this is. When it changes (practice switched on or off, trading mode changed) the page
    # must start a new baseline, not announce every order of the other set as new.
    return {'ctx': 'sim' if user.sim_enabled else mode,
            'items': [{'id': o.id, 'symbol': o.symbol, 'side': o.side, 'qty': o.qty, 'status': o.status,
                      'entry': o.entry, 'stop': o.stop, 'fill_price': o.fill_price, 'pnl': o.pnl,
                      'exit_reason': o.exit_reason, 'mode': o.mode, 'source': o.source} for o in rows]}


def trades_snapshot(db: Session, user: User, mode: str = '') -> dict:
    """Consolidated live Trades view (pnl + open positions + working orders + semi tickets awaiting Confirm) in ONE call — the payload the
    SSE `/api/stream?channel=trades` pushes, so the FE replaces its 5s poll with a server push. Same data
    the individual /api/pnl, /api/positions, /api/working-orders endpoints return."""
    from ..order_engine import _price_map
    pm = _price_map(db, user)
    opens = (_scope(db.query(Order).filter_by(user_id=user.id, status='open'), user, mode)
             .order_by(Order.created_at.desc()).all())
    pend = (_scope(db.query(Order).filter_by(user_id=user.id, status='pending'), user, mode)
            .order_by(Order.created_at.desc()).all())
    # Semi tickets waiting for Confirm ride the same push, so a new one appears without a page refresh.
    waits = (_scope(db.query(Order).filter_by(user_id=user.id, status='awaiting'), user, mode)
             .order_by(Order.created_at.desc()).limit(50).all())
    # Everything the page needs first; the hints last, so that nothing going wrong in them can touch the figures.
    pos = [o.public(last_price=pm.get(_bare(o.symbol))) for o in opens]
    wrk = [o.public(last_price=pm.get(_bare(o.symbol))) for o in pend] + _fyers_working(db, user, mode, pm)
    tickets = [o.public(last_price=pm.get(_bare(o.symbol))) for o in waits]
    pnl = compute_pnl(db, user, mode)
    running = round(sum((i['unrealized'] or 0) for i in pos), 2)
    from ..lessons import on_rows
    pos, wrk, tickets = (on_rows(db, user, rows, kind, mode) for rows, kind in ((pos, 'open'), (wrk, 'working'), (tickets, 'awaiting')))
    return {'pnl': pnl, 'awaiting': {'items': tickets, 'total': len(tickets)},
            'positions': {'items': pos, 'total': len(pos), 'running_pnl': running},
            'working': {'items': wrk, 'total': len(wrk)}}


def _capital_today(db: Session, user: User, mode: str = ''):
    """Today's account capital (server/capital.py: one account, one capital) and how much of the INTRADAY
    slice the auto-trader has in use. Read-only: live figures are the ones the order engine took this morning
    from FYERS; no broker call here. None for practice simulation, or live before today's figure exists."""
    try:
        from radar.control import user_settings
        from radar.utils import load_config
        from .. import capital as cap_mod, order_engine as oe
        if user.sim_enabled:
            return None
        live = cap_mod.account_mode(user) == 'live'
        if mode and (mode == 'live') != live:
            return None                     # the page is showing the other book
        cfg = load_config()
        sdata = user_settings(user.settings.data if user.settings else None)
        snap = cap_mod.snapshot(db, user, cfg)
        if snap is None or not snap.get('total'):
            return None
        intraday = oe._effective_capital(db, user, float(snap['intraday']), sdata, cfg)   # + today's booked P&L
        # The ENGINE's own figure (the sum its margin gate and Confirm use): margin recorded on the app's open and
        # working rows of this mode. Positions taken in the FYERS app carry no figure here - the label says so.
        # (No practice page reaches here: _capital_today is None in practice.)
        used = oe.committed_margin(db, user, 'live' if live else 'paper')
        slots = int(sdata.get('max_concurrent_positions', cfg.get('max_concurrent_positions', 0)) or 0)
        # "N of M positions": the ENGINE's own count for its position limit, from the engine's own helpers (the
        # formula of order_engine._slots_left: auto rows open / being filled / awaiting Confirm + hand-placed FYERS
        # positions + adopted rows). A web request never starts a broker read: the hand-placed positions are counted
        # from the FYERS snapshot ALREADY CACHED, fetched once here and passed in; with no cached snapshot they are
        # left out and the page says so.
        held, excl_manual = None, False
        if slots:
            manual = 0
            if live:
                try:
                    from .. import broker_orders as bo
                    app_id, _tok = oe._live_creds(db, user)
                    bsnap = bo._pnl_cache_get(app_id, bo._PNL_TTL) if app_id else None
                    if bsnap:
                        manual = len(oe._manual_positions(db, user, bsnap))
                    elif app_id:
                        excl_manual = True
                except Exception:
                    excl_manual = True
            held = (db.query(Order).filter(Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')),
                                           Order.status.in_(oe._HELD_STATES)).count()
                    + manual + len(oe._fyers_held(db, user)))
        # LIVE: what FYERS itself says is free right now - it counts EVERY position, also the ones opened in the FYERS app
        # (owner 2026-12-22: margin fully used by a hand-placed BHARTIARTL, the page still showed 1.4 lakh free). One
        # broker read a minute at most, shared by all pods; None when it cannot be read (the page then says so).
        broker_free = broker_used = None
        if live:
            try:
                from .. import broker_orders as bo
                app_id, tok = oe._live_creds(db, user)
                if app_id and tok:
                    broker_free = float(bo.fetch_funds(app_id, tok, max_age=60))
                    if snap.get('cash_sod'):
                        broker_used = max(0.0, float(snap['cash_sod']) - broker_free)
            except Exception:
                broker_free = broker_used = None
        return {'capital': round(intraday), 'source': 'fyers' if live else 'settings',
                'broker_free': None if broker_free is None else round(broker_free),
                'broker_used': None if broker_used is None else round(broker_used),
                'cash_sod': round(float(snap.get('cash_sod') or 0)),
                'account_total': round(snap['total']), 'swing_share_pct': snap['swing_share_pct'],
                'swing_target': round(snap['swing_target']), 'swing_value': round(snap['swing_value']),
                'swing_reserved': round(snap['swing_reserved']),
                'used': round(used), 'free': round(max(0.0, intraday - used)),
                'used_scope': 'app_orders',          # margin on app-placed orders only
                'positions': held, 'positions_full': bool(slots and held is not None and held >= slots),
                'positions_excl_manual': excl_manual, 'max_positions': slots or None}
    except Exception:
        return None


def net_pnl(o, rates) -> float:
    """A closed order's NET P&L as the pages show it. A live close books FYERS's GROSS result (FYERS charges at the
    broker and its API reports no per-trade charges), so an ESTIMATE of the charges is subtracted - labelled as such in
    the UI. Paper / practice rows already carry their modelled charges."""
    from .. import charges
    p = o.pnl or 0
    g = o.gross_pnl if o.gross_pnl is not None else p
    if o.mode == 'live' and not (o.charges or 0) and o.exit_price is not None:
        try:
            return g - charges.row_charges(o, o.exit_price, rates).get('total', 0.0)   # the parts actually traded
        except Exception:
            pass
    return p


def compute_pnl(db: Session, user: User, mode: str = '') -> dict:
    """Single source of truth for Running vs Realised P&L — used by both /api/pnl (Trades) and
    /api/insights so the two pages can never disagree.

    Running P&L = this (in-progress) session's live total: trades closed THIS session + open
                  positions marked-to-market at the current price. It "runs" as prices move.
    Realised P&L = only what is BOOKED from sessions that have ENDED. Closing a trade mid-session
                  does NOT realise it. (Simulation is perpetual practice -> nothing is ever realised;
                  everything shows as the running total.)"""
    from datetime import timezone

    from radar.utils import IST, now_ist
    from ..order_engine import _price_map
    closed = _scope(db.query(Order).filter_by(user_id=user.id, status='closed'), user, mode).all()
    open_orders = _scope(db.query(Order).filter_by(user_id=user.id, status='open'), user, mode).all()
    working = _scope(db.query(Order).filter_by(user_id=user.id, status='pending'), user, mode).count()
    pm = _price_map(db, user)

    now = now_ist()
    today = now.date()
    sim_ctx = bool(user.sim_enabled)
    real_session_ended = now.strftime('%H:%M') >= '15:30'   # NSE equity close

    # LIVE view: the page is about the current SESSION - the last trading day until the next one opens - so after
    # midnight, before the open and at weekends it still shows the session that just traded (owner, 2026-12-18).
    # Paper / practice are unchanged: the calendar day.
    # The ACTUAL view shows the real account - FYERS's own figures - whatever mode the account trades in right now. (It used
    # to also need the account to be in Live: switched to Paper, the Actual page fell back to the app's own estimate and the
    # history looked thousands of rupees different from FYERS - owner, 2026-12-22.)
    live_view = (not sim_ctx) and mode == 'live'
    sday = today
    if live_view:
        try:
            from .. import fyers_pnl as _fp
            sday = _fp.session_day(now)
        except Exception:
            sday = today

    def _sess_date(o):
        d = o.closed_at or o.created_at
        if d is None:
            return today
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(IST).date()

    from .. import charges
    from radar.utils import load_config
    rates = charges.rates_from_config(load_config())

    realised = today_closed = today_closed_gross = 0.0
    day_gross = day_net = 0.0     # every close whose session date is TODAY (IST), whether or not the session has ended
    for o in closed:
        g = o.gross_pnl if o.gross_pnl is not None else (o.pnl or 0)   # pre-cost
        p = net_pnl(o, rates)                             # NET (live: gross less an ESTIMATE of the charges)
        if not sim_ctx and _sess_date(o) == sday:
            day_gross += g
            day_net += p
        ended = (not sim_ctx) and (_sess_date(o) < today or
                                   (_sess_date(o) == today and real_session_ended))
        if ended:
            realised += p
        else:
            today_closed += p
            today_closed_gross += g
    # Open positions are marked-to-market GROSS (not yet closed, so no charges booked). For the NET view,
    # subtract the round-trip charges that WOULD apply if each were closed now at its CMP.
    open_gross = open_charges = 0.0
    for o in open_orders:
        px = pm.get(_bare(o.symbol))
        open_gross += (o.public(last_price=px)['unrealized'] or 0)
        if px:
            try:
                open_charges += charges.row_charges(o, px, rates).get('total', 0.0)
            except Exception:
                pass
    # A win is a trade that made money AFTER charges (live: after the ESTIMATED charges - a live row's `pnl` is
    # gross, so a trade whose gross did not cover its costs is not a win). All of this book's closed app trades,
    # all time: `win_scope` says so, for the tile's label.
    wins = [o for o in closed if net_pnl(o, rates) > 0]
    # Live insights come from the BROKER (#9/#10): the engine warms a realized/unrealized/net snapshot;
    # here we only READ the cache (no broker call, no quota spent). None when cold (engine idle / no broker).
    broker_pnl = None
    try:
        from ..broker_orders import broker_pnl_cached
        from .. import scanners
        own = scanners._own_broker(db, user)
        if own is not None:
            broker_pnl = broker_pnl_cached(own.app_id)
    except Exception:
        broker_pnl = None
    # LIVE (owner's rule 2026-12-17): FYERS's account figures are THE numbers; the app's own trades are shown as
    # a part of them. `fyers_today` carries FYERS's ACTUAL charges for today once its reports have the day.
    fyers_today = None
    fyers_state = None            # 'cleared': FYERS was read but has already cleared the session's positions
    fyers_error = False           # True: the live figures could not be prepared (see the except below)
    broker = None                 # 'ok' | 'no_login' (not logged in to FYERS yet today) | 'no_broker'
    if live_view:
        checked = False           # True once display_snapshot has vetted broker_pnl for the session
        try:
            from datetime import timedelta as _td
            from .. import fyers_pnl
            broker = fyers_pnl.broker_state(db, user)
            if broker == 'ok' and not broker_pnl:
                # No FYERS figure to show (outside market hours the engine does not read positions): read it once in
                # the background, so the page's next refresh shows FYERS's figure instead of "app trades only".
                fyers_pnl.warm_snapshot_async(db, user)
            # Outside session hours FYERS's positions are still the session's until FYERS clears them: keep that figure
            # (provisional) so it is still shown after the login expires or the positions are cleared ...
            fyers_pnl.persist_session_snapshot(db, user, broker_pnl, now)
            # ... and show the snapshot only if it can stand for the session (not an emptied list, not a read from
            # before the session opened).
            had = bool(broker_pnl)
            emptied = had and not broker_pnl.get('eq_per_symbol')
            broker_pnl = fyers_pnl.display_snapshot(broker_pnl, now)
            checked = True
            if had and broker_pnl is None and emptied:
                fyers_state = 'cleared'               # FYERS answered, but no longer lists the session's positions
            fyers_today = fyers_pnl.today_row(db, user, now, day=sday)
            # After the close this also asks FYERS's reports for the day (throttled, in the background), so the
            # actual charges show here without the Insights page being opened.
            fyers_pnl.refresh_async(db, user, today - _td(days=5), today, slot='recent')   # its own throttle slot
        except Exception as e:
            # A failure BEFORE display_snapshot vetted the snapshot: it could be the PREVIOUS session's. Never show it
            # unchecked - drop it and say so (a snapshot already vetted stays).
            print(f'[pnl] live FYERS figures unavailable for user {user.id}: {type(e).__name__}: {e}')
            fyers_today = None
            if not checked:
                broker_pnl = None
            fyers_error = True
    return {'capital': _capital_today(db, user, mode),
            'live_view': live_view, 'fyers_today': fyers_today, 'broker': broker,
            # the session the live figures are about (ISO day) and whether that is the calendar day
            'session_day': sday.isoformat(), 'session_is_today': sday == today, 'fyers_state': fyers_state,
            'fyers_error': fyers_error,
            'win_scope': 'all_time', 'win_basis': 'est_charges' if (mode == 'live' and not sim_ctx) else 'charges',
            # The app's own trades TODAY (IST day), for the "of which app trades" lines and the app-only tiles. NOT
            # the running/realised split below: that moves today's closes to "realised" at 15:30, which made these
            # read 0.00 all evening. Charges are an estimate.
            'app_realised_today': round(day_gross, 2), 'app_unrealised': round(open_gross, 2),
            'app_charges_est': round((day_gross - day_net) + open_charges, 2),
            'app_today_gross': round(day_gross + open_gross, 2),
            'app_today_net': round(day_net + open_gross - open_charges, 2),
            'realised': round(realised, 2), 'running_pnl': round(today_closed + open_gross, 2),
            'running_pnl_gross': round(today_closed_gross + open_gross, 2),
            'running_pnl_net': round(today_closed + open_gross - open_charges, 2),
            'broker_pnl': broker_pnl,
            'trades': len(closed), 'open': len(open_orders), 'working': working, 'wins': len(wins),
            'sim': sim_ctx, 'win_rate': round(100 * len(wins) / len(closed), 1) if closed else 0}


@router.get('/pnl')
def pnl(user: User = Depends(require_user), db: Session = Depends(get_db), mode: str = ''):
    seed_demo_orders(db, user)
    return compute_pnl(db, user, mode)
