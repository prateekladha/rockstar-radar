"""GET /version returns the app name and version as JSON — public, read-only (like /healthz).
Regression test so the endpoint stays registered and its shape/version source don't drift."""
import unittest

import radar


class VersionEndpointTest(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from server.main import app
        self.client = TestClient(app)

    def test_version_returns_name_and_version(self):
        r = self.client.get('/version')
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual(j['name'], 'Rockstar Radar')
        self.assertEqual(j['version'], radar.__version__)
        self.assertTrue(j['version'])   # non-empty, e.g. '1.0.0'

    def test_version_needs_no_auth(self):
        # Public endpoint: no session/cookie -> still 200 (not 401/redirect).
        r = self.client.get('/version', follow_redirects=False)
        self.assertEqual(r.status_code, 200)


if __name__ == '__main__':
    unittest.main()
