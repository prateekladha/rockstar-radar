"""/api responses carry an X-Request-ID header: the caller's value when provided,
a fresh UUID otherwise. Bodies are untouched."""
import unittest

from fastapi.testclient import TestClient

from server.main import app


class RequestIdMiddlewareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # TestClient runs the lifespan in-process (init_db + schedulers are guarded by
        # env flags in CI, so this stays lightweight). It does not start a network server.
        cls.client = TestClient(app)

    def test_reuses_incoming_request_id(self):
        resp = self.client.get('/auth/config', headers={'X-Request-ID': 'caller-abc-123'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('X-Request-ID'), 'caller-abc-123')

    def test_generates_uuid_when_absent(self):
        resp = self.client.get('/auth/config')
        self.assertEqual(resp.status_code, 200)
        req_id = resp.headers.get('X-Request-ID')
        self.assertIsNotNone(req_id)
        # The generated value must be a valid UUID.
        import uuid
        self.assertIsInstance(uuid.UUID(req_id), uuid.UUID)


if __name__ == '__main__':
    unittest.main()
