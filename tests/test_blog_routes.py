"""The static blog: /blog lists the posts and /blog/<slug> serves web/dist/blog/<slug>.html (server/main.py).

One generic route serves every post, so these run against a temporary blog folder rather than the built SPA
(web/dist is absent on a clean runner)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from server import main


class BlogRoutesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        dist = Path(self._tmp.name) / 'dist'
        (dist / 'blog').mkdir(parents=True)
        (dist / 'blog' / 'index.html').write_text('<h1>LISTING</h1>', encoding='utf-8')
        (dist / 'blog' / 'how-to-connect-fyers.html').write_text('<h1>CONNECT</h1>', encoding='utf-8')
        (dist / 'blog' / 'getting-started.html').write_text('<h1>START</h1>', encoding='utf-8')
        (Path(self._tmp.name) / 'secret.html').write_text('OUTSIDE THE SITE', encoding='utf-8')
        (dist / 'index.html').write_text('SPA SHELL', encoding='utf-8')
        (dist / 'blog' / '.hidden.html').write_text('HIDDEN', encoding='utf-8')
        self._p = patch.object(main, 'WEB_DIST', dist)
        self._p.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        self._p.stop()
        self._tmp.cleanup()

    def test_listing_is_served_with_and_without_the_trailing_slash(self):
        for url in ('/blog', '/blog/'):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertIn('LISTING', r.text)
            self.assertTrue(r.headers['content-type'].startswith('text/html'))

    def test_the_existing_post_is_still_served(self):
        r = self.client.get('/blog/how-to-connect-fyers')
        self.assertEqual(r.status_code, 200)
        self.assertIn('CONNECT', r.text)
        self.assertTrue(r.headers['content-type'].startswith('text/html'))

    def test_a_new_post_needs_no_route_of_its_own(self):
        r = self.client.get('/blog/getting-started')
        self.assertEqual(r.status_code, 200)
        self.assertIn('START', r.text)

    def test_the_html_address_serves_the_same_post(self):
        r = self.client.get('/blog/getting-started.html')
        self.assertEqual(r.status_code, 200)
        self.assertIn('START', r.text)

    def test_a_trailing_slash_serves_the_same_post(self):
        r = self.client.get('/blog/getting-started/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('START', r.text)
        self.assertEqual(self.client.get('/blog/no-such-post/').status_code, 404)

    def test_the_404_is_a_styled_page_that_links_back_to_the_guides(self):
        r = self.client.get('/blog/no-such-post')
        self.assertEqual(r.status_code, 404)
        self.assertIn('Page not found', r.text)
        self.assertIn('href="/blog"', r.text)
        self.assertIn('noindex', r.text)
        self.assertIn('viewport', r.text)

    def test_an_unknown_post_is_a_404(self):
        r = self.client.get('/blog/no-such-post')
        self.assertEqual(r.status_code, 404)
        self.assertNotIn('LISTING', r.text)

    def test_index_is_the_listing_not_a_post(self):
        self.assertEqual(self.client.get('/blog/index').status_code, 404)

    def test_odd_names_are_refused(self):
        for slug in ('.hidden', 'Getting-Started', 'getting_started', 'getting-started%00', '..%5Csecret',
                     'a' * 81):
            r = self.client.get('/blog/' + slug)
            self.assertEqual(r.status_code, 404, slug)
            self.assertNotIn('HIDDEN', r.text, slug)

    def test_traversal_never_reaches_a_file_outside_the_blog(self):
        # An encoded slash makes the path two segments, so it is not a blog post at all (where a built SPA exists its
        # catch-all answers); whatever answers, it must not be a file outside the built site.
        for slug in ('..%2F..%2Fsecret', '%2E%2E%2F%2E%2E%2Fsecret.html', '..%2F..%2Fsecret.html',
                     'x%2F..%2F..%2F..%2Fsecret.html'):
            r = self.client.get('/blog/' + slug)
            self.assertNotIn('OUTSIDE THE SITE', r.text, slug)
        self.assertIsNone(main._blog_file('../../secret.html'))
        self.assertIsNone(main._blog_file('../index.html'))          # inside the site, but not in the blog folder
        self.assertIsNotNone(main._blog_file('getting-started.html'))

    def test_slug_rule(self):
        for ok in ('getting-started', 'a', 'post-2', '2026-review'):
            self.assertTrue(main._blog_slug_ok(ok), ok)
        for bad in ('', 'index', '../secret', 'a/b', 'a.b', 'A', 'a b', 'a_b', 'é', 'a' * 81):
            self.assertFalse(main._blog_slug_ok(bad), bad)

    def test_no_built_site_is_a_404_not_an_error(self):
        with patch.object(main, 'WEB_DIST', Path(self._tmp.name) / 'missing'):
            self.assertEqual(self.client.get('/blog/getting-started').status_code, 404)
            self.assertEqual(self.client.get('/blog').status_code, 404)


    def test_a_nested_path_under_blog_is_a_real_404_not_the_app_shell(self):
        for url in ('/blog/a/b', '/blog/getting-started/extra', '/blog/a/b/c/'):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 404, url)
            self.assertNotIn('SPA SHELL', r.text)
            self.assertIn('/blog', r.text)                      # the blog's own "not found" page, with a way back


if __name__ == '__main__':
    unittest.main()
