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
    """REAL intraday candles for `symbol` on `day` (default today): the full session from the broker's
    history API, falling back to the scanner's partial per-day file (see scanners.chart_candles). Returns an
    empty candle list with a `reason` when neither has data — never a synthetic series."""
    from .. import scanners
    data = scanners.chart_candles(db, user, symbol, day, tf)
    live = scanners.chart_is_live(data.get('day', day))
    return {'symbol': data.get('symbol', symbol), 'tf': tf, 'candles': data.get('candles') or [],
            'or_high': data.get('or_high'), 'or_low': data.get('or_low'),
            'day': data.get('day', day), 'reason': data.get('reason', ''),
            'source': data.get('source', ''), 'partial': bool(data.get('partial')),
            # live = keep polling; ltp = the feed's latest price so the last candle moves between refreshes
            'live': live, 'ltp': scanners.chart_ltp(db, user, symbol) if live else None}
