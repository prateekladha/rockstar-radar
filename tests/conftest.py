"""Per-process engine caches keyed by broker order id must not leak between tests: every test's fake broker numbers
its orders from 1001 again, so a cached value for '1003' from one test would be applied to another test's '1003'."""
import sys

import pytest


@pytest.fixture(autouse=True)
def _fresh_order_id_caches():
    oe = sys.modules.get('server.order_engine')
    if oe is not None:
        # (_RELIEF_*: the loss-limit relief's trade book, read budget and last figure, kept per user id)
        for name in ('_TRUE_PRICED', '_BOOK_FLAG', '_RELIEF_BOOK', '_RELIEF_EXTRA', '_RELIEF_LAST',
                     '_RELIEF_PRICE_AT'):
            getattr(oe, name, {}).clear()
        # A test that runs the engine loop through its shutdown leaves the module's stop flag SET; every later
        # tick() would then skip all live syncing (order-dependent failures). Each test starts with no shutdown.
        oe._STOPPING = None
    yield


# A sample FYERS symbol master (column 4 = tick size, column 9 = FYERS symbol; see broker_orders._parse_tick_map).
_MASTER = '''1,RELIANCE INDUSTRIES,0,1,0.1,INE1,0915-1530,2026-11-06,,NSE:RELIANCE-EQ,10,10,2885,RELIANCE
2,VODAFONE IDEA,0,1,0.01,INE2,0915-1530,2026-11-06,,NSE:IDEA-EQ,10,10,14366,IDEA
3,MRF LTD,0,1,5.0,INE3,0915-1530,2026-11-06,,NSE:MRF-EQ,10,10,2277,MRF
4,STATE BANK,0,1,0.05,INE4,0915-1530,2026-11-06,,NSE:SBIN-EQ,10,10,3045,SBIN
5,EXAMPLE,0,1,0.05,INE5,0915-1530,2026-11-06,,NSE:X-EQ,10,10,1,X
6,EXAMPLE Y,0,1,0.05,INE6,0915-1530,2026-11-06,,NSE:Y-EQ,10,10,2,Y
'''


@pytest.fixture(autouse=True)
def _symbol_master(tmp_path):
    """Every test sees the SAME sample symbol master, never the developer's cached data/nse_symbols.csv (git-ignored,
    absent on CI). Without one, `tick_sizes_loaded()` is False and the live order path refuses to trade - by design -
    so tests passed locally and failed on a clean runner. Tests that need their own master patch
    `_tick_master_path` / `_tick_master_paths` themselves; those patches sit on top of this one."""
    from unittest.mock import patch
    from server import broker_orders as bo
    path = tmp_path / 'nse_symbols.csv'
    path.write_text(_MASTER, encoding='utf-8')
    bo._TICK_MAP.clear(); bo._TICK_MTIME = None
    with patch.object(bo, '_tick_master_paths', return_value=[path]):
        yield
    bo._TICK_MAP.clear(); bo._TICK_MTIME = None


@pytest.fixture(autouse=True)
def _no_page_broker_reads():
    """The Trades page starts a background FYERS positions read when it has no figure to show
    (fyers_pnl.warm_snapshot_async). No test may start a real broker read: it is switched off here, and the tests of
    that function switch it on with the read itself mocked."""
    from server import fyers_pnl
    fyers_pnl.PAGE_READS = False
    fyers_pnl._SNAP_AT.clear()
    yield
    fyers_pnl.PAGE_READS = True
