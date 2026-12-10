"""Swing momentum list + its paper model portfolio (read-only; places no orders)."""
from __future__ import annotations

import threading

from fastapi import APIRouter, Depends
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
