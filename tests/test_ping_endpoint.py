"""GET /api/ping returns a fixed read-only JSON health response, unauthenticated."""
import unittest

from fastapi.testclient import TestClient

from radar.api import app


class PingEndpointTest(unittest.TestCase):
    def test_returns_ok_and_service_over_http(self):
        client = TestClient(app)
        resp = client.get('/api/ping')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'ok': True, 'service': 'rockstar-radar'})


if __name__ == '__main__':
    unittest.main()
