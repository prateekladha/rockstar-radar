"""App identity endpoint — the app name and version as JSON, for deploy/ops checks.

Mounted unprefixed at `/version` (same top-level, unauthenticated style as `/healthz` and
`/readyz` in server/main.py — a probe/ops route, not part of the `/api` user surface).
The app name comes from the canonical `radar.__app_name__` constant so route and tests share
one source of truth.
"""
from __future__ import annotations

from fastapi import APIRouter

import radar

router = APIRouter(tags=['ops'])


def _resolve_version() -> str:
    """radar.__version__, falling back to installed package metadata, never raising."""
    v = getattr(radar, '__version__', None)
    if v:
        return str(v)
    try:
        from importlib.metadata import version as _dist_version
        return _dist_version('rockstar-radar')
    except Exception:
        return 'unknown'


@router.get('/version')
def version():
    return {'name': radar.__app_name__, 'version': _resolve_version()}
