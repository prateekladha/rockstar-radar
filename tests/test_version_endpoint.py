"""GET /version returns the app name + version as JSON (read-only, unauthenticated)."""
import unittest

from fastapi.testclient import TestClient

from server.main import app


class VersionEndpointTest(unittest.TestCase):
    def test_returns_name_and_version_over_http(self):
        client = TestClient(app)
        resp = client.get('/version')
        self.assertEqual(resp.status_code, 200)
        out = resp.json()
        self.assertEqual(set(out), {'name', 'version'})
        self.assertEqual(out['name'], 'Rockstar Radar')
        self.assertIsInstance(out['version'], str)
        self.assertTrue(out['version'])


if __name__ == '__main__':
    unittest.main()
