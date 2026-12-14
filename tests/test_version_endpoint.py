"""GET /version returns the app name and version as JSON — a tiny, public, read-only identity route."""
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import radar
from server.routers import version as version_router


class VersionEndpointTests(unittest.TestCase):
    def test_returns_app_name_and_version(self):
        out = version_router.version()
        self.assertEqual(out, {'name': radar.__app_name__, 'version': radar.__version__})
        self.assertTrue(out['version'])

    def test_route_is_registered_without_prefix(self):
        # Mounted top-level like /healthz and /readyz, not under /api.
        paths = {r.path for r in version_router.router.routes}
        self.assertIn('/version', paths)
        self.assertNotIn('/api/version', paths)

    def test_app_serves_version_as_json(self):
        from server.main import app
        r = TestClient(app).get('/version')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {'name': radar.__app_name__, 'version': radar.__version__})

    def test_missing_dunder_version_falls_back_to_package_metadata(self):
        with mock.patch.object(radar, '__version__', None), \
                mock.patch('importlib.metadata.version', return_value='9.9.9'):
            out = version_router.version()
        self.assertEqual(out, {'name': radar.__app_name__, 'version': '9.9.9'})

    def test_missing_dunder_version_and_metadata_returns_unknown(self):
        with mock.patch.object(radar, '__version__', None), \
                mock.patch('importlib.metadata.version', side_effect=Exception('not installed')):
            out = version_router.version()
        self.assertEqual(out, {'name': radar.__app_name__, 'version': 'unknown'})


if __name__ == '__main__':
    unittest.main()
