"""scripts/indexnow.py against a local fake site + fake IndexNow endpoint (nothing reaches a real search engine)."""
import importlib.util
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('indexnow', ROOT / 'scripts' / 'indexnow.py')
inx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inx)

KEY = '0123456789abcdef0123456789abcdef'


class FakeWeb:
    """Serves /sitemap.xml and /<key>.txt like the real site, and records POST /indexnow."""

    def __init__(self, pages=('/', '/blog', '/blog/a', '/blog/b'), key_body=KEY):
        self.posts = []
        self.script = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == '/sitemap.xml':
                    locs = ''.join(f'<url><loc>{outer.site}{p}</loc></url>' for p in pages)
                    body = ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                            + locs + '</urlset>').encode()
                elif self.path == f'/{KEY}.txt' and key_body is not None:
                    body = key_body.encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                outer.posts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                status = outer.script.pop(0) if outer.script else 200
                self.send_response(status)
                self.end_headers()

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.site = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.endpoint = self.site + '/indexnow'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class IndexNowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.public = Path(self.tmp.name)
        (self.public / f'{KEY}.txt').write_text(KEY)
        (self.public / 'robots.txt').write_text('User-agent: *')
        (self.public / 'llms.txt').write_text('# not a key')

    def tearDown(self):
        self.tmp.cleanup()

    def _submit(self, web, **kw):
        kw.setdefault('endpoint', web.endpoint)
        return inx.submit(web.site, public=self.public, backoff=0, **kw)

    def test_find_key_and_keygen_is_idempotent(self):
        self.assertEqual(inx.find_key(self.public), KEY)
        self.assertEqual(inx.keygen(self.public), KEY)
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir()
        k = inx.keygen(empty)
        self.assertRegex(k, r'^[0-9a-f]{32}$')
        self.assertEqual((empty / f'{k}.txt').read_text(), k)
        self.assertEqual(inx.keygen(empty), k)

    def test_file_to_url_mapping(self):
        s = 'https://intraday.live'
        self.assertEqual(inx.url_for_file('web/public/blog/how-to-connect-fyers.html', s), s + '/blog/how-to-connect-fyers')
        self.assertEqual(inx.url_for_file('web/public/blog/index.html', s), s + '/blog')
        self.assertEqual(inx.url_for_file('web/src/Landing.jsx', s), s + '/')
        self.assertIsNone(inx.url_for_file('server/main.py', s))
        self.assertIsNone(inx.url_for_file('web/src/Radar.jsx', s))
        self.assertIsNone(inx.changed_files('0000000000000000000000000000000000000000'))
        self.assertIsNone(inx.changed_files(''))
        self.assertIsNone(inx.changed_files('not a sha; rm -rf /'))

    def test_submits_all_sitemap_urls_without_a_previous_deploy(self):
        web = FakeWeb()
        try:
            self.assertTrue(self._submit(web, since=''))
            self.assertEqual(len(web.posts), 1)
            p = web.posts[0]
            self.assertEqual(p['host'], '127.0.0.1')
            self.assertEqual(p['key'], KEY)
            self.assertEqual(p['keyLocation'], f'{web.site}/{KEY}.txt')
            self.assertEqual(p['urlList'], [web.site + u for u in ('/', '/blog', '/blog/a', '/blog/b')])
        finally:
            web.close()

    def test_submits_only_changed_pages(self):
        web = FakeWeb()
        try:
            with patch.object(inx, 'changed_files', return_value=['server/x.py', 'web/public/blog/a.html']):
                self.assertTrue(self._submit(web, since='abc1234'))
            self.assertEqual(web.posts[0]['urlList'], [web.site + '/blog/a'])
            with patch.object(inx, 'changed_files', return_value=['server/x.py']):
                self.assertTrue(self._submit(web, since='abc1234'))
            self.assertEqual(len(web.posts), 1)                   # nothing public changed -> no POST
        finally:
            web.close()

    def test_key_file_not_live_skips_without_posting(self):
        web = FakeWeb(key_body=None)
        try:
            self.assertFalse(self._submit(web, submit_all=True))
            self.assertEqual(web.posts, [])
        finally:
            web.close()

    def test_retries_429_then_accepts_202(self):
        web = FakeWeb()
        web.script = [429, 202]
        try:
            self.assertTrue(self._submit(web, submit_all=True))
            self.assertEqual(len(web.posts), 2)
        finally:
            web.close()

    def test_4xx_is_reported_not_retried_and_never_fails_the_deploy(self):
        web = FakeWeb()
        web.script = [403]
        try:
            self.assertFalse(self._submit(web, submit_all=True))
            self.assertEqual(len(web.posts), 1)
            web.script = [422]
            with patch.object(inx, 'PUBLIC', self.public), patch.object(inx, 'ENDPOINT', web.endpoint):
                self.assertEqual(inx.main(['submit', '--site', web.site, '--all', '--endpoint', web.endpoint]), 0)
                web.script = [422]
                self.assertEqual(inx.main(['submit', '--site', web.site, '--all', '--endpoint', web.endpoint,
                                           '--strict']), 1)
        finally:
            web.close()

    def test_unreachable_site_never_fails(self):
        with patch.object(inx, 'PUBLIC', self.public):
            self.assertEqual(inx.main(['submit', '--site', 'http://127.0.0.1:9', '--all']), 0)

    def test_batches_of_at_most_max_urls(self):
        web = FakeWeb(pages=[f'/blog/p{i}' for i in range(5)])
        try:
            with patch.object(inx, 'MAX_URLS', 2):
                self.assertTrue(self._submit(web, submit_all=True))
            self.assertEqual([len(p['urlList']) for p in web.posts], [2, 2, 1])
        finally:
            web.close()

    def test_dry_run_sends_nothing(self):
        web = FakeWeb()
        try:
            self.assertTrue(self._submit(web, submit_all=True, dry_run=True))
            self.assertEqual(web.posts, [])
        finally:
            web.close()


if __name__ == '__main__':
    unittest.main()
