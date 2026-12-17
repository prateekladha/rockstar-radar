"""Swing momentum list + its paper model portfolio, and each user's own swing orders (confirm / skip)."""
from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ..auth import require_admin, require_user
from ..db import get_db
from ..models import User

router = APIRouter(tags=['swing'])


@router.get('/api/swing')
def get_swing(user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import swing
    return swing.view(db)


@router.post('/api/swing/refresh')
def refresh_swing(user: User = Depends(require_admin)):
    """Fetch the latest daily prices and recompute, in the background (about 25 minutes; it is paced so open
    charts keep working). Before the close it updates prices but leaves today's unfinished bar out."""
    from .. import swing
    from ..db import SessionLocal
    with SessionLocal() as chk:
        if swing.status(chk).get('running'):
            return JSONResponse({'error': 'A refresh is already running.'}, status_code=409)

    def run():
        db = SessionLocal()
        try:
            swing.refresh(db)
        except Exception as e:
            print(f'[swing] refresh failed: {type(e).__name__}: {e}')
        finally:
            db.close()
    threading.Thread(target=run, name='swing-refresh', daemon=True).start()
    return {'started': True}


# ---- the user's own swing orders (stages 2-3; server/swing_orders.py) ----------------------------------
@router.get('/api/swing/mine')
def my_swing(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """The caller's swing mode, capital, holdings (valued at the last stored close) and orders."""
    from .. import swing_orders
    return swing_orders.user_view(db, user)


def _act(fn, user: User, order_id: int, db: Session):
    from .. import swing_orders
    try:
        o = fn(db, user, order_id)
    except swing_orders.SwingError as e:
        return JSONResponse({'error': str(e)}, status_code=e.status)
    return {'order': o.public()}


@router.post('/api/swing/orders/{order_id}/confirm')
def confirm_swing_order(order_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Confirm an order waiting for you (owner only, status awaiting, before 15:00 on its fill day). A live
    order is then placed by the next execution run (from 09:20 on trading days, every few minutes until 15:00);
    a paper one fills at the fill day's open, or the next open if confirmed after 09:15."""
    from .. import swing_orders
    return _act(swing_orders.confirm, user, order_id, db)


@router.post('/api/swing/orders/{order_id}/skip')
def skip_swing_order(order_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)):
    from .. import swing_orders
    return _act(swing_orders.skip, user, order_id, db)


@router.post('/api/swing/orders/{order_id}/resolve')
async def resolve_swing_order(order_id: int, request: Request, user: User = Depends(require_user),
                              db: Session = Depends(get_db)):
    """Settle an UNCONFIRMED live order after checking FYERS: {"filled": true, "qty": n, "price": p} or
    {"filled": false}. Owner only."""
    from .. import swing_orders
    try:
        body = await request.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    if not isinstance(body.get('filled'), bool):            # a real JSON true/false: the string "false" is truthy
        return JSONResponse({'error': '"filled" must be true or false.'}, status_code=400)
    try:
        o = swing_orders.resolve(db, user, order_id, filled=body['filled'],
                                 qty=body.get('qty'), price=body.get('price'))
    except swing_orders.SwingError as e:
        return JSONResponse({'error': str(e)}, status_code=e.status)
    return {'order': o.public()}
