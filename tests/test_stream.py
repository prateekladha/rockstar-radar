"""SSE stream snapshot (server.routers.stream._snapshot) branch coverage, DB mocked.

(The /api/stream route registration mirrors the trading router exactly — prefix='/api' + @router.get —
which serves in prod via `uvicorn server.main:app`; not asserted here because the local FastAPI build
represents prefixed-router routes differently, so even /api/positions looks "absent" locally.)
"""
import unittest
from unittest import mock

from server.routers import stream


class StreamSnapshotTest(unittest.TestCase):
    def test_missing_user_returns_error_and_closes_session(self):
        with mock.patch.object(stream, 'SessionLocal') as SL:
            db = SL.return_value
            db.get.return_value = None            # user not found
            r = stream._snapshot('trades', 999, {})
        self.assertIsInstance(r, dict)
        self.assertIn('error', r)
        db.close.assert_called_once()             # session always released (finally)

    def test_unknown_channel_returns_error_without_snapshot(self):
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch.object(stream, 'trades_snapshot') as ts:
            db = SL.return_value
            db.get.return_value = object()        # a valid (non-None) user
            r = stream._snapshot('bogus-channel', 999, {})
        self.assertIn('error', r)
        ts.assert_not_called()

    def test_trades_channel_delegates_to_trades_snapshot(self):
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch.object(stream, 'trades_snapshot', return_value={'pnl': {}}) as ts:
            db = SL.return_value
            db.get.return_value = object()
            r = stream._snapshot('trades', 5, {'mode': 'paper'})
        ts.assert_called_once()
        self.assertEqual(r, {'pnl': {}})

    def test_journal_channel_passes_int_paging(self):
        # Regression: the journal endpoint declares page/page_size as Query(...) objects; called directly
        # here (not via FastAPI) every such param MUST be passed as a real int, or the default stays a
        # Query object and paginate() throws -> the stream pushes {error} -> the FE crashes on .items.
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch('server.routers.insights.journal', return_value={'items': []}) as jn:
            db = SL.return_value
            db.get.return_value = object()
            r = stream._snapshot('journal', 7, {'page': '2'})
        kw = jn.call_args.kwargs
        self.assertIsInstance(kw['page'], int)
        self.assertIsInstance(kw['page_size'], int)
        self.assertEqual(r, {'items': []})


if __name__ == '__main__':
    unittest.main()
