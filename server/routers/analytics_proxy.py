"""First-party PostHog proxy: the web app posts analytics to our own `/ingest/*`, and this forwards it to PostHog.

Why here: on the old VM Caddy did this (deploy/oci/Caddyfile). On the cluster the ingress sends every path to the web
app, so `/ingest/*` reached the SPA catch-all and every event was dropped. Keeping it first-party means ad-blockers
don't drop events and the browser never talks to a third-party host.

Rules:
  * `/ingest/static/*` and `/ingest/array/*` -> PostHog's asset host; everything else -> the ingest host
    (PostHog's own reverse-proxy mapping).
  * Only what PostHog needs is forwarded: method, path, query, body, content headers, user agent and the client's IP
    (for geo). The app's session cookie and Authorization header are NEVER forwarded.
  * No login required (page views fire before sign-in). Bodies are capped; an unreachable PostHog returns 502 quietly
    - analytics must never break the app.
"""
from __future__ import annotations

import os

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import Response

router = APIRouter()

INGEST_HOST = os.environ.get('POSTHOG_INGEST_HOST', 'https://us.i.posthog.com')
ASSETS_HOST = os.environ.get('POSTHOG_ASSETS_HOST', 'https://us-assets.i.posthog.com')
MAX_BODY = 2 * 1024 * 1024            # 2 MB: event batches are a few KB; nothing legitimate is bigger
MAX_PATH = 512
# Only the paths posthog-js itself uses are forwarded - this is not a general proxy to PostHog's hosts.
_ALLOWED = frozenset({'e', 'i', 'batch', 'decide', 'flags', 's', 'engage', 'capture', 'track', 'array', 'static',
                      'config', 'api'})
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_FORWARD = ('content-type', 'content-encoding', 'user-agent', 'accept', 'accept-language', 'origin', 'referer')
_RETURN = ('content-type', 'cache-control', 'etag', 'last-modified', 'access-control-allow-origin',
           'access-control-allow-credentials', 'access-control-allow-headers', 'access-control-allow-methods')
_client: httpx.AsyncClient | None = None


class _NoCookies(httpx.Cookies):
    """A cookie jar that never stores anything: the client is shared by every visitor, so a cookie PostHog sets on
    one response must never be sent with another visitor's request - not even one already in flight."""
    def extract_cookies(self, response) -> None:        # called by httpx as soon as response headers arrive
        return None

    def set(self, *a, **k) -> None:
        return None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        c = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
        c._cookies = _NoCookies()          # (the public setter would copy into a plain jar)
        _client = c
    return _client


def upstream_url(path: str) -> str:
    """Where a request for `/ingest/<path>` goes (PostHog's reverse-proxy mapping)."""
    path = path.lstrip('/')
    host = ASSETS_HOST if path.startswith(('static/', 'array/')) else INGEST_HOST
    return f'{host}/{path}'


def allowed(path: str) -> bool:
    """A path posthog-js uses (first segment on the allow-list), of sane length, without traversal or control bytes."""
    path = path.lstrip('/')
    if not path or len(path) > MAX_PATH or '..' in path or '\\' in path:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in path):
        return False
    return path.split('/', 1)[0].split('?', 1)[0] in _ALLOWED


async def _read_capped(request: Request) -> bytes | None:
    """The request body, or None as soon as it passes MAX_BODY (a chunked body is never read whole first)."""
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY:
            return None
    return bytes(buf)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get('x-forwarded-for', '')
    return fwd.split(',')[0].strip() or (request.client.host if request.client else '')


@router.api_route('/ingest/{path:path}', methods=['GET', 'POST', 'OPTIONS'], include_in_schema=False)
async def ingest(path: str, request: Request):
    if not allowed(path):
        return Response(status_code=400)
    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > MAX_BODY:
        return Response(status_code=413)
    body = await _read_capped(request)
    if body is None:
        return Response(status_code=413)
    headers = {k: v for k, v in ((h, request.headers.get(h)) for h in _FORWARD) if v}
    ip = _client_ip(request)
    if ip:
        headers['x-forwarded-for'] = ip
    client = _http()
    try:
        up = await client.request(request.method, upstream_url(path), params=request.query_params,
                                  content=body or None, headers=headers)
    except httpx.InvalidURL:
        return Response(status_code=400)
    except Exception:                      # analytics must never break the app (or show a traceback)
        return Response(status_code=502)
    finally:
        client.cookies.clear()             # belt and braces: the jar already refuses every cookie (_NoCookies)
    out = {k: up.headers[k] for k in _RETURN if k in up.headers}
    out['x-content-type-options'] = 'nosniff'
    # httpx already decoded any compression, so content-encoding/length are never copied back.
    return Response(content=up.content, status_code=up.status_code, headers=out)
