"""Server-Sent Events (SSE) push — replaces the FE's per-view polling with a server stream.

The live Trades/feed data is one-way (server -> client), so SSE is the right tool (simpler + more
proxy-friendly than WebSocket; raw HTTP, works through Caddy with no upgrade handshake). Each connection
runs ONE server-side loop that snapshots the user's data and pushes only on change (a comment keepalive
otherwise). The FE (`useStream`) swaps its setInterval for an EventSource and falls back to polling if SSE
never connects (e.g. a proxy strips it).

Scale note: one long-lived connection per viewer; the sync DB snapshot runs in the threadpool. Fine for
the current tenant count — revisit (shared fan-out / async driver) before a large concurrent-user base.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from .. import scanners
from ..db import SessionLocal
from ..models import User
from .trading import trades_snapshot

router = APIRouter(prefix='/api', tags=['stream'])

_POLL_SECONDS = 3
# Channels that are re-read less often than every tick (the pipeline check re-reads the whole radar state and
# three tables; 10s is live enough for a status line, and it was 60s as a browser poll).
_CHANNEL_SECONDS = {'pipeline': 10, 'notify': 5}


def _snapshot(channel: str, user_id: int, params: dict) -> dict:
    """Fresh short-lived DB session per tick (never hold one for the connection's lifetime). `params` are
    the stream's query params (mode, and Journal's filters). Channel data functions are the same ones the
    REST endpoints use — called directly (their Depends() defaults are overridden by the explicit args)."""
    db = SessionLocal()
    try:
        u = db.get(User, user_id)
        if u is None:
            return {'error': 'user not found'}
        mode = params.get('mode', '') or ''
        if channel == 'trades':
            return trades_snapshot(db, u, mode)
        if channel == 'radar':
            return scanners.radar_state(db, u)           # ORB radar (replaces the 3s /api/radar poll)
        if channel == 'smc':
            return scanners.smc_state_for_ui(db, u)      # SMC radar (replaces the 3s /api/smc-radar poll)
        if channel == 'notify':
            from .trading import notify_snapshot         # today's orders, for browser notifications
            return notify_snapshot(db, u)
        if channel == 'pipeline':
            from .pipeline import pipeline_health        # the Radar page's pipeline line (was a 60s poll)
            return pipeline_health(user=u, db=db)
        if channel == 'alerts':
            from .alerts import get_alerts
            return get_alerts(user=u, db=db)             # 15s /api/alerts
        if channel == 'sim':
            from .simulation import list_sim_runs        # 5s /api/sim/runs (Pydantic -> json dict)
            return {'runs': [r.model_dump(mode='json') for r in list_sim_runs(user=u, db=db)]}
        if channel == 'journal':
            from .insights import journal                # 20s /api/journal — filtered/paginated
            return journal(user=u, db=db, day=params.get('day', ''), q=params.get('q', ''),
                           side=params.get('side', ''), view=params.get('view', 'all'),
                           sort=params.get('sort', 'time'), page=int(params.get('page') or 1),
                           page_size=int(params.get('page_size') or 25), mode=params.get('mode', ''))
        return {'error': f'unknown channel: {channel}'}
    finally:
        db.close()


def _signed_in_user_id(request: Request) -> int:
    """The signed-in user's id, on a database session closed straight away. A stream stays open as long as the page does:
    with require_user (Depends(get_db)) every open page kept one database connection for its whole life (found
    2026-12-22), and the web pod may hold only a few - several open tabs or phones would have used them all."""
    from fastapi import HTTPException
    from ..auth import current_user
    db = SessionLocal()
    try:
        user = current_user(request, db)
        if user is None:
            raise HTTPException(status_code=401, detail='Not authenticated')
        return user.id
    finally:
        db.close()


@router.get('/stream')
async def stream(request: Request, channel: str = Query('trades'),
                 user_id: int = Depends(_signed_in_user_id)) -> StreamingResponse:
    """SSE stream for a channel (trades/radar/smc/pipeline/alerts/sim/journal). Pushes a JSON snapshot on change;
    comment keepalive otherwise. All extra query params (mode, and Journal's filters) flow to _snapshot."""
    params = {k: v for k, v in request.query_params.items() if k != 'channel'}

    async def gen():
        yield 'retry: 5000\n\n'          # tell EventSource to reconnect after 5s on drop
        last = None
        while True:
            try:
                payload = json.dumps(await run_in_threadpool(_snapshot, channel, user_id, params),
                                     default=str)
            except Exception as e:       # never kill the stream on a transient snapshot error
                payload = json.dumps({'error': type(e).__name__})
            if payload != last:
                yield f'data: {payload}\n\n'
                last = payload
            else:
                yield ': keepalive\n\n'   # SSE comment — keeps the connection warm, ignored by clients
            await asyncio.sleep(_CHANNEL_SECONDS.get(channel, _POLL_SECONDS))

    return StreamingResponse(gen(), media_type='text/event-stream', headers={
        'Cache-Control': 'no-cache, no-transform',
        'X-Accel-Buffering': 'no',        # disable proxy buffering (nginx); Caddy streams by default
        'Connection': 'keep-alive',
    })
