"""GET /version returns the app name + version as JSON (read-only, unauthenticated)."""
import unittest

from server.main import api_version


class VersionEndpointTest(unittest.TestCase):
    def test_returns_name_and_version(self):
        out = api_version()
        self.assertEqual(set(out), {'name', 'version'})
        self.assertEqual(out['name'], 'Rockstar Radar')
        self.assertIsInstance(out['version'], str)
        self.assertTrue(out['version'])


if __name__ == '__main__':
    unittest.main()
