"""GET /version returns the app name + version as JSON (public, unauthenticated deploy metadata)."""
import unittest

from radar import __version__
from server.main import app


class VersionEndpointTest(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.client = TestClient(app)

    def test_returns_name_and_version(self):
        r = self.client.get('/version')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {'name': 'Rockstar Radar', 'version': __version__})

    def test_not_shadowed_by_spa_catch_all(self):
        # The SPA catch-all (/{full_path:path}) must not swallow /version — it has to be JSON.
        r = self.client.get('/version')
        self.assertTrue(r.headers['content-type'].startswith('application/json'))


if __name__ == '__main__':
    unittest.main()
