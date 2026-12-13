"""Public liveness endpoint for uptime monitoring.

Unauthenticated and dependency-free on purpose: an external prober only needs to know the web pod is
up and serving HTTP. Deliberately does NOT touch the DB, broker, scanner or scheduler, so a downstream
outage never makes the endpoint report unhealthy (that is `/readyz`'s job, which is internal).

Mounted at `/api/health` so it is distinct from the K8s probe paths (`/healthz`, `/readyz`).
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix='/api', tags=['health'])


@router.get('/health')
def health() -> dict[str, str]:
    return {'status': 'ok'}
