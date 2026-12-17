"""The first-party PostHog proxy at /ingest/* (server/routers/analytics_proxy.py)."""
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.routers import analytics_proxy as ap


class AnalyticsProxyTest(unittest.TestCase):
    def setUp(self):
        self.seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.url.path == '/e/boom':
                raise httpx.ConnectError('down')
            return httpx.Response(200, json={'ok': 1}, headers={'cache-control': 'no-store', 'set-cookie': 'x=1'})

        app = FastAPI()
        app.include_router(ap.router)

        @app.get('/{full_path:path}')
        def spa(full_path: str):                      # the SPA catch-all that used to swallow /ingest
            return {'spa': full_path}

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self._p = patch.object(ap, '_http', return_value=self.http)
        self._p.start()
        self.client = TestClient(app)

    def tearDown(self):
        self._p.stop()

    def test_events_go_to_the_ingest_host_with_body_query_and_client_ip(self):
        r = self.client.post('/ingest/e/?ip=1&ver=1.2', content=b'{"event":"$pageview"}',
                             headers={'content-type': 'application/json', 'x-forwarded-for': '203.0.113.9, 10.0.0.1',
                                      'cookie': 'session=SECRET', 'authorization': 'Bearer SECRET'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {'ok': 1})
        req = self.seen[0]
        self.assertEqual(str(req.url), 'https://us.i.posthog.com/e/?ip=1&ver=1.2')
        self.assertEqual(req.content, b'{"event":"$pageview"}')
        self.assertEqual(req.headers['x-forwarded-for'], '203.0.113.9')
        self.assertEqual(req.headers['content-type'], 'application/json')

    def test_the_apps_cookie_and_authorization_never_reach_posthog(self):
        self.client.post('/ingest/e/', content=b'{}', headers={'cookie': 'session=SECRET', 'authorization': 'Bearer SECRET'})
        req = self.seen[0]
        self.assertNotIn('cookie', req.headers)
        self.assertNotIn('authorization', req.headers)
        self.assertNotIn('SECRET', str(req.headers))

    def test_static_and_array_assets_go_to_the_assets_host(self):
        self.client.get('/ingest/static/array.js')
        self.client.get('/ingest/array/phc_x/config.js')
        self.client.get('/ingest/decide?v=3')
        self.assertEqual([str(r.url) for r in self.seen],
                         ['https://us-assets.i.posthog.com/static/array.js',
                          'https://us-assets.i.posthog.com/array/phc_x/config.js',
                          'https://us.i.posthog.com/decide?v=3'])

    def test_it_is_not_swallowed_by_the_spa_catch_all(self):
        self.assertEqual(self.client.get('/ingest/decide').json(), {'ok': 1})
        self.assertEqual(self.client.get('/trades').json(), {'spa': 'trades'})

    def test_posthogs_cookies_are_not_passed_back(self):
        r = self.client.get('/ingest/decide')
        self.assertNotIn('set-cookie', r.headers)
        self.assertEqual(r.headers['cache-control'], 'no-store')

    def test_an_unreachable_posthog_is_a_quiet_502(self):
        self.assertEqual(self.client.post('/ingest/e/boom', content=b'{}').status_code, 502)

    def test_oversized_bodies_are_refused_without_calling_posthog(self):
        r = self.client.post('/ingest/e/', content=b'x' * (ap.MAX_BODY + 1))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.seen, [])

    def test_path_tricks_are_refused(self):
        self.assertEqual(self.client.get('/ingest/..%2F..%2Fapi/me').status_code, 400)
        self.assertEqual(self.seen, [])

    def test_posthogs_cookies_never_carry_to_the_next_request(self):
        self.client.get('/ingest/decide')              # upstream answers with set-cookie: x=1
        self.client.get('/ingest/decide')
        self.assertNotIn('cookie', self.seen[1].headers)

    def test_the_real_shared_client_never_stores_a_cookie_even_mid_flight(self):
        # The proxy's own client (not the test's): a response's Set-Cookie must not be kept at ANY moment, so a
        # request already in flight for another visitor can never carry it.
        import asyncio
        self._p.stop()
        try:
            ap._client = None
            real = ap._http()
            resp = httpx.Response(200, headers={'set-cookie': 'sess=USER_A; Path=/'},
                                  request=httpx.Request('GET', 'https://us.i.posthog.com/decide'))
            real.cookies.extract_cookies(resp)            # what httpx does when the headers arrive
            self.assertEqual(len(real.cookies.jar), 0)
            self.assertIsInstance(real.cookies, ap._NoCookies)
            asyncio.run(real.aclose())
        finally:
            ap._client = None
            self._p.start()

    def test_only_posthog_paths_are_forwarded(self):
        for bad in ('/ingest/anything/else', '/ingest/admin', '/ingest/%00', '/ingest/e/' + 'a' * 600):
            self.assertEqual(self.client.get(bad).status_code, 400, bad)
        self.assertEqual(self.seen, [])
        for ok in ('/ingest/e/', '/ingest/i/v0/e/', '/ingest/batch/', '/ingest/flags/?v=2', '/ingest/s/',
                   '/ingest/array/phc_x/config', '/ingest/static/recorder.js', '/ingest/api/surveys/'):
            self.assertEqual(self.client.get(ok).status_code, 200, ok)

    def test_responses_carry_nosniff(self):
        self.assertEqual(self.client.get('/ingest/decide').headers['x-content-type-options'], 'nosniff')

    def test_a_chunked_oversized_body_is_refused(self):
        def gen():
            for _ in range(5):
                yield b'x' * (ap.MAX_BODY // 4)
        r = self.client.post('/ingest/e/', content=gen())
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.seen, [])

    def test_upstream_mapping(self):
        self.assertEqual(ap.upstream_url('e/'), 'https://us.i.posthog.com/e/')
        self.assertEqual(ap.upstream_url('/static/x.js'), 'https://us-assets.i.posthog.com/static/x.js')


if __name__ == '__main__':
    unittest.main()
