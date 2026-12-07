"""Candlestick data for the in-app chart. Real intraday candles come from the scanner's per-day
journal CSV (scanners.chart_candles); session replay below is the richer, state-aware view."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..auth import require_user
from ..db import get_db
from ..models import User

router = APIRouter(tags=['charts'])


@router.get('/api/replay/{symbol}')
def replay(symbol: str, user: User = Depends(require_user), db: Session = Depends(get_db),
           day: str = Query('')):
    """Session replay for one stock — real candles and real state transitions from the scanner
    that is feeding this user's radar. Unlike /api/chart this is never synthetic: if no scan is
    running there is nothing to replay, and we say so rather than inventing a series.

    `day` is the session the caller believes it is asking about (the journal browses past days).
    The scanner only holds the CURRENT session in memory, so a mismatch is refused rather than
    silently answered with today's bars under yesterday's heading.
    """
    from .. import scanners
    # Proxies to the scanner pod on the web pod (where no ControlCenter lives); runs locally otherwise.
    return scanners.replay_state(db, user, symbol, day)


@router.get('/api/chart/{symbol}')
def chart(symbol: str, user: User = Depends(require_user), db: Session = Depends(get_db),
          tf: str = Query('5m'), base: float = Query(0), day: str = Query('')):
    """REAL intraday candles for `symbol` on `day` (default today), sourced from the scanner's
    per-day journal CSV via scanners.chart_candles. Returns an empty candle list with a `reason`
    when nothing was recorded — never a synthetic series, so the chart can't look live when it isn't."""
    from .. import scanners
    data = scanners.chart_candles(db, user, symbol, day, tf)
    return {'symbol': symbol, 'tf': tf, 'candles': data.get('candles') or [],
            'or_high': data.get('or_high'), 'or_low': data.get('or_low'),
            'day': data.get('day', day), 'reason': data.get('reason', '')}
