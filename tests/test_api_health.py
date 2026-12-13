"""Regression test: public uptime probe GET /api/health.

The endpoint is hit through ``TestClient`` on the real ``server.main.app`` so the whole import chain,
middleware stack (SessionMiddleware) and router registration are exercised — exactly what an external
uptime monitor does: no session cookie, no Authorization header, no redirect, JSON body.

``TestClient`` is constructed without the context-manager form on purpose: that skips app startup, so
the lifespan (DB init, scheduler, order engine) never runs during a unit test — a plain route lookup
does not need it.
"""
from __future__ import annotations

import unittest

HEALTH_PATH = '/api/health'
OK_BODY = {'status': 'ok'}


class ApiHealthTests(unittest.TestCase):
    def test_get_api_health_returns_ok_json_without_auth(self):
        from fastapi.testclient import TestClient
        from server.main import app

        client = TestClient(app)
        r = client.get(HEALTH_PATH, follow_redirects=False)

        self.assertNotIn(r.status_code, (301, 302, 307, 401, 403), r.text)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), OK_BODY)
        self.assertEqual(r.headers['content-type'].split(';')[0].strip(), 'application/json')


if __name__ == '__main__':
    unittest.main()
