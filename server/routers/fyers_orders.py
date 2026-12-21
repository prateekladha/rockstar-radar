"""Changing, from this app, the owner's own UNFILLED intraday orders that were placed in the FYERS app (owner 2026-12-21).

Only on the owner's tap, one order at a time; the engine itself never touches these orders. FYERS's order book is read
first, and only a plain intraday equity order that is still waiting and that the app did not place can be changed.
  qty / entry / trigger  -> changed at FYERS (limit price; a stop order's trigger, its limit moves along)
  stop / target          -> FYERS keeps none on an unfilled entry order: saved here (FyersOrderPlan) and used by
                            order_engine._adopt_position when the order fills and the platform starts managing it
  cancel                 -> cancelled at FYERS"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth import require_user
from ..db import get_db
from ..models import FyersOrderPlan, Order, User
from ..watchpins import bare as _bare

router = APIRouter(prefix='/api', tags=['trading'])
FIELDS = ('qty', 'entry', 'trigger', 'stop', 'target')


def _err(msg: str, code: int = 400):
    return JSONResponse({'error': msg}, status_code=code)


def working_items(db: Session, user: User, items: list) -> list:
    """The listed FYERS orders with what can be edited here, and the stop / target an entry order will get when it
    fills: the owner's own, else (stop only) the platform's default stop."""
    if not items:
        return []
    from ..order_engine import _default_stop
    plans = {p.broker_order_id: p for p in db.query(FyersOrderPlan).filter(
        FyersOrderPlan.user_id == user.id,
        FyersOrderPlan.broker_order_id.in_([str(i.get('broker_order_id')) for i in items])).all()}
    held = {_bare(s) for (s,) in db.query(Order.symbol).filter(
        Order.user_id == user.id, Order.mode == 'live', Order.sim == 0, Order.status == 'open').all()}
    out = []
    for i in items:
        i = {**i, 'editable': ['qty'], 'trigger': i.get('stop_price')}
        if (i.get('product') or 'INTRADAY') != 'INTRADAY':
            out.append({**i, 'editable': None})          # a cover / bracket order: FYERS holds its stop, changed there
            continue
        if i.get('type') == 'limit':
            i['editable'].append('entry')
        elif i.get('type') in ('stop', 'stop-limit'):
            i['editable'].append('trigger')
        if i.get('kind') == 'entry' and _bare(i['symbol']) not in held:
            # (a stock already held keeps the stop and target of that position: the new shares join it)
            i['editable'] += ['stop', 'target']
            p = plans.get(str(i['broker_order_id']))
            i['stop'], i['target'] = (p.stop, p.target) if p else (None, None)
            ref = i.get('trigger') or i.get('entry')     # a stop order fills from its trigger, not its outer limit
            if i['stop'] is None and ref:
                try:
                    i['stop'], i['stop_auto'] = _default_stop(db, i['symbol'], i['side'], float(ref))[0], True
                except Exception:
                    pass
        out.append(i)
    return out


def _refresh_list(user: User, bid: str, **changes) -> None:
    """Show the change at once; the engine rewrites the whole list from FYERS within seconds. cancel=True drops it."""
    from ..broker_orders import manual_working, set_manual_working
    try:
        items = manual_working(user.id)
        if changes.pop('cancel', False):
            items = [i for i in items if str(i.get('broker_order_id')) != bid]
        else:
            items = [{**i, **changes} if str(i.get('broker_order_id')) == bid else i for i in items]
        set_manual_working(user.id, items)
    except Exception:
        pass


def _load(db: Session, user: User, bid: str):
    """((app_id, token, this order's row, the whole order book), None) or (None, error response)."""
    from ..broker_orders import OrderError, fetch_orderbook
    from ..order_engine import _app_tagged, _live_creds, _one_book
    if user.sim_enabled or getattr(user, 'trading_mode', 'paper') != 'live' or not _one_book(user):
        return None, _err('Orders placed in FYERS can be changed here only in Live mode with two-way sync on.', 409)
    app_id, token = _live_creds(db, user)
    if not (app_id and token):
        return None, JSONResponse({'error': 'Log in to your broker for today to change this order.', 'need_login': True},
                                  status_code=403)
    try:
        book = fetch_orderbook(app_id, token)
    except OrderError as e:
        return None, _err(f'FYERS could not be read just now ({e}). Nothing was changed.', 502)
    row = book.get(bid)
    if row is None:
        return None, _err('This order is not in your FYERS order book for today.', 404)
    if row.get('status') != 'pending':
        return None, _err('This order is no longer waiting at FYERS (filled, cancelled or rejected).', 409)
    if _app_tagged(row.get('tag')) or db.query(Order.id).filter(       # any login's trade (two can share an account)
            Order.mode == 'live', Order.status.in_(('open', 'pending')),
            (Order.stop_order_id == bid) | (Order.target_order_id == bid) | (Order.exit_order_id == bid)
            | (Order.broker_order_id == bid)).first():
        return None, _err('This order belongs to a trade the platform manages. Change it on that trade.', 409)
    sym = str(row.get('symbol') or '')
    if str(row.get('product') or '').upper() != 'INTRADAY' or not (sym.startswith('NSE:') and sym.endswith('-EQ')):
        return None, _err('Only plain intraday share orders can be changed here. Change this one in the FYERS app.')
    return (app_id, token, row, book), None


def _plan(db: Session, user: User, bid: str):
    return db.query(FyersOrderPlan).filter_by(user_id=user.id, broker_order_id=bid).first()


def _entry_error(db: Session, user: User, bid: str, row: dict, held_stop, *, old: tuple, new: tuple, stop=None,
                 target=None):
    """Checks a change to an order that opens or adds to a position. `old` / `new` = (quantity, first price it can fill
    at, worst price it can fill at): the same price for a limit order; the trigger and the limit for a stop order.
      * the stop and target must be on the right side of the first fill price;
      * a change that RAISES the rupees at risk must stay within the owner's risk-per-trade limit, like every order in
        the app - measured from the worst fill to the stop these shares will really have: the stop of the position they
        join (`held_stop`), else the owner's for this order, else the platform's default."""
    from ..order_engine import _default_stop
    from .trading import _risk_limit
    long = int(row['side']) == 1
    (q0, first0, worst0), (q1, first1, worst1) = old, new
    if q1 <= q0 and (first1, worst1) == (first0, worst0) and stop is None and target is None:
        return None                                      # only made smaller: always allowed
    if not first1 or not worst1:
        return _err('This order has no price at FYERS, so its risk cannot be worked out. Change it in the FYERS app.')
    p = _plan(db, user, bid) if held_stop is None else None
    saved = held_stop if held_stop is not None else (p.stop if p else None)
    default = lambda ref: _default_stop(db, row['symbol'], 'LONG' if long else 'SHORT', float(ref))[0]
    s1 = stop if stop is not None else (saved if saved is not None else default(first1))
    t1 = target if target is not None else (p.target if p else None)
    if stop is None and held_stop is not None and ((s1 >= first1) if long else (s1 <= first1)):
        return _err(f"Your position in this stock has its stop at {s1:g}, which is already past {first1:g}: shares "
                    'bought there would be stopped out at once. Lower the quantity or cancel this order instead.'
                    if long else f"Your position in this stock has its stop at {s1:g}, which is already past {first1:g}: "
                    'shares sold there would be stopped out at once. Lower the quantity or cancel this order instead.')
    if (s1 >= first1) if long else (s1 <= first1):
        return _err(f"The stop ({s1:g}) must be {'below' if long else 'above'} the entry ({first1:g})."
                    + ('' if stop is not None else ' Change the stop first.'))
    if t1 is not None and ((t1 <= first1) if long else (t1 >= first1)):
        return _err(f"The target ({t1:g}) must be {'above' if long else 'below'} the entry ({first1:g})."
                    + ('' if target is not None else ' Change the target first.'))
    risk1 = abs(worst1 - s1) * q1
    if first0 and worst0:
        s0 = saved if saved is not None else default(first0)
        if risk1 <= abs(worst0 - s0) * q0 + 1e-6:
            return None
    limit, pct, _ = _risk_limit(db, user, SimpleNamespace(source='manual'))
    if pct == 0:
        return None
    if limit is None:
        return _err('Your risk limit could not be worked out just now, so the order can only be made smaller or its '
                    'stop tighter. Try again in a moment.', 409)
    if risk1 > limit + 1e-6:
        return _err(f'That would risk ₹{round(risk1):,} — over your limit of ₹{round(limit):,}. Lower the quantity '
                    'or tighten the stop.')
    return None


def _save_plan(db: Session, user: User, bid: str, field: str, value: float) -> None:
    for _ in range(2):
        n = (db.query(FyersOrderPlan).filter_by(broker_order_id=bid, user_id=user.id)
             .update({field: value}, synchronize_session=False))
        if not n:
            db.add(FyersOrderPlan(broker_order_id=bid, user_id=user.id, **{field: value}))
        try:
            db.commit()
            return
        except IntegrityError:                           # saved twice at the same moment: update the row that won
            db.rollback()
    raise RuntimeError('plan not saved')


@router.post('/fyers-orders/{bid}/cancel')
def cancel_fyers_order(bid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from ..broker_orders import OrderError, cancel_live_order
    got, err = _load(db, user, bid)
    if err is not None:
        return err
    app_id, token, _, _ = got
    try:
        cancel_live_order(app_id, token, bid)
    except OrderError as e:
        return _err(f'FYERS did not confirm the cancel ({e}). Check the order in the FYERS app.')
    print(f'[fyers-order] user {user.id} cancelled {bid}')
    _refresh_list(user, bid, cancel=True)
    return {'ok': True}


@router.post('/fyers-orders/{bid}/{field}')
async def change_fyers_order(bid: str, field: str, request: Request, user: User = Depends(require_user),
                             db: Session = Depends(get_db)):
    from ..broker_orders import OrderError, _tick, fetch_positions, modify_live_order, modify_stop_leg
    from ..order_engine import _app_tagged
    if field not in FIELDS:
        return _err('Unknown field.', 404)
    try:
        body = await request.json()
        raw = float(body.get(field))
        value = int(raw) if field == 'qty' else raw
    except (TypeError, ValueError, AttributeError, OverflowError):
        return _err('Enter a number.')
    if not 0 < raw < 1e9 or value != raw:
        return _err('Quantity must be a whole number of at least 1.' if field == 'qty' else 'Enter a price above zero.')
    got, err = _load(db, user, bid)
    if err is not None:
        return err
    app_id, token, row, book = got
    sym, typ, side = row['symbol'], row.get('type'), int(row['side'])
    qty0, filled = int(row.get('qty') or 0), int(row.get('filled_qty') or 0)
    if field != 'qty':
        value = _tick(value, sym)
        if value <= 0:
            return _err('Enter a price above zero.')
    limit0, trig0 = float(row.get('limit_price') or 0) or None, float(row.get('stop_price') or 0) or None
    first0 = trig0 if typ in (3, 4) else limit0
    worst0 = limit0 if typ in (1, 4) else trig0
    try:
        positions = fetch_positions(app_id, token)
    except OrderError as e:
        return _err(f'Your FYERS positions could not be read just now ({e}). Nothing was changed.', 502)
    net = int((positions.get(_bare(sym)) or {}).get('net_qty') or 0)
    is_exit = net * side < 0
    if field in ('stop', 'target') and net:
        return _err(f'You already hold {_bare(sym)}: set the stop and target on that position.', 409)
    if filled and field in ('qty', 'stop', 'target'):
        return _err('Part of this order has already filled. Change its quantity in the FYERS app.' if field == 'qty'
                    else 'Part of this order has already filled: set the stop and target on the position.', 409)
    if field == 'entry' and typ != 1:
        return _err('This is not a limit order: change its trigger price instead.')
    if field == 'trigger' and (typ not in (3, 4) or not trig0):
        return _err('This order has no trigger price.')
    if is_exit:
        if field == 'qty' and value > qty0:
            # Every waiting order that can fill TOGETHER with this one may never sell more than is held. A platform-managed
            # stop beside a limit (or limit beside a stop) is the other half of a pair - only one of them fills, and the
            # platform resizes it - so it is not counted; the platform's target beside a limit is (a fast move fills both).
            legs = {b for r in db.query(Order.stop_order_id, Order.target_order_id).filter(
                Order.user_id == user.id, Order.mode == 'live', Order.status == 'open').all() for b in r if b}
            own = managed = 0
            for k, v in book.items():
                if k == bid or v.get('status') != 'pending' or _bare(str(v.get('symbol') or '')) != _bare(sym) \
                        or int(v.get('side') or 0) != side or str(v.get('product') or 'INTRADAY').upper() == 'CNC':
                    continue
                left = int(v.get('qty') or 0) - int(v.get('filled_qty') or 0)
                if k in legs or _app_tagged(v.get('tag')):
                    managed += left if (v.get('type') in (3, 4)) == (typ in (3, 4)) else 0
                else:
                    own += left
            if value + own + managed > abs(net):
                why = ' and '.join([f'your other exit orders cover {own}'] * bool(own)
                                   + [f"the position's own {'stop' if typ in (3, 4) else 'target'} covers {managed}"] * bool(managed))
                return _err(f'You hold {abs(net)} {_bare(sym)}' + (f'; {why}' if why else '')
                            + ': a bigger exit order could close more than you hold and open a position the other way.')
    else:
        held = [float(s) for (s, q) in db.query(Order.stop, Order.symbol).filter(
            Order.user_id == user.id, Order.mode == 'live', Order.sim == 0, Order.status == 'open',
            Order.side == ('LONG' if side == 1 else 'SHORT')).all() if s and _bare(q) == _bare(sym)] if net else []
        held_stop = (min(held) if side == 1 else max(held)) if held else None
        old = (qty0, first0, worst0)
        new = {'qty': (value, first0, worst0), 'entry': (qty0, value, value),
               'trigger': (qty0, value, value + (worst0 - first0) if first0 and worst0 else value)}.get(field, old)
        err = _entry_error(db, user, bid, row, held_stop, old=old, new=new,
                           stop=value if field == 'stop' else None, target=value if field == 'target' else None)
        if err is not None:
            return err
    try:
        if field in ('stop', 'target'):
            _save_plan(db, user, bid, field, value)
        elif field == 'entry':
            modify_live_order(app_id, token, bid, order_type=1, limit_price=value, symbol=sym)
            _refresh_list(user, bid, entry=value)
        elif field == 'trigger':
            modify_stop_leg(app_id, token, bid, row=row, trigger=value, symbol=sym)
            _refresh_list(user, bid, stop_price=value)
        else:
            if typ in (3, 4):
                modify_stop_leg(app_id, token, bid, row=row, qty=value, symbol=sym)
            else:
                # only the quantity: a price sent back could undo one changed a moment ago
                modify_live_order(app_id, token, bid, order_type=int(typ), qty=value, symbol=sym)
            _refresh_list(user, bid, qty=value)
    except OrderError as e:
        return _err(f'FYERS did not confirm the change ({e}). Check the order in the FYERS app before trying again.')
    print(f'[fyers-order] user {user.id} changed {field} of {bid} to {value:g}')
    return {'ok': True, field: value}
