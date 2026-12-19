"""Read-only export of the decision log (server/decision_log.py) for the daily study. Own rows only."""
from __future__ import annotations
from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from radar.utils import now_ist

from .. import decision_log
from ..auth import require_user
from ..db import get_db
from ..listing import envelope, paginate
from ..models import DecisionLog, User

router = APIRouter(tags=['decision-log'])

MAX_PAGE_SIZE = 2000


@router.get('/api/decision-log')
def export(user: User = Depends(require_user), db: Session = Depends(get_db),
           from_: str = Query('', alias='from'), to: str = Query(''), kind: str = Query(''),
           order_id: int | None = Query(None), page: int = Query(1, ge=1),
           page_size: int = Query(500, ge=1, le=MAX_PAGE_SIZE)):
    """The signed-in user's decision-log rows for IST trading days `from`..`to` (YYYY-MM-DD, inclusive; both
    default to today), oldest first, paged. Optional `kind` (comma-separated) and `order_id` filters.
    `decision_log.join_day(items)` turns a day's rows into per-ticket / per-position records."""
    today = now_ist().date().isoformat()
    lo, hi = (from_ or '').strip() or today, (to or '').strip() or (from_ or '').strip() or today
    try:
        date.fromisoformat(lo), date.fromisoformat(hi)
    except ValueError:
        return JSONResponse({'error': 'from / to must be dates as YYYY-MM-DD.'}, status_code=400)
    if lo > hi:
        return JSONResponse({'error': 'from must not be after to.'}, status_code=400)
    q = db.query(DecisionLog).filter(DecisionLog.user_id == user.id, DecisionLog.day >= lo, DecisionLog.day <= hi)
    kinds = [k.strip() for k in (kind or '').split(',') if k.strip()]
    if kinds:
        q = q.filter(DecisionLog.kind.in_(kinds))
    if order_id is not None:
        q = q.filter(DecisionLog.order_id == order_id)
    total, rows = paginate(q.order_by(DecisionLog.at.asc(), DecisionLog.id.asc()), page, page_size)
    return envelope(total, page, page_size, items=[decision_log.public(r) for r in rows],
                    **{'from': lo, 'to': hi})
