"""Shared helper for live-path tests: provide a cached FYERS symbol master so the live-entry guard
``broker_orders.tick_sizes_loaded()`` passes without a network download.

``broker_orders._ensure_tick_sizes`` deliberately never downloads under pytest, so any test that
exercises ``_place_auto_order`` on the LIVE path must load a master itself — otherwise the engine
refuses the entry and returns None (the CI failure: ``AttributeError: 'NoneType' object has no
attribute 'id'`` in tests/test_live_e2e.py and ``... 'mode'`` in tests/test_place_auto_order.py).

tests/test_live_hardening.py carries the same master for its own tick-size tests; this module is the
reusable version so the live E2E / auto-order tests don't each duplicate the setup.
"""
import tempfile
from pathlib import Path
from unittest.mock import patch

from server import broker_orders as bo

MASTER = '''1,RELIANCE INDUSTRIES,0,1,0.1,INE1,0915-1530,2026-11-06,,NSE:RELIANCE-EQ,10,10,2885,RELIANCE
2,VODAFONE IDEA,0,1,0.01,INE2,0915-1530,2026-11-06,,NSE:IDEA-EQ,10,10,14366,IDEA
3,MRF LTD,0,1,5.0,INE3,0915-1530,2026-11-06,,NSE:MRF-EQ,10,10,2277,MRF
4,STATE BANK,0,1,0.05,INE4,0915-1530,2026-11-06,,NSE:SBIN-EQ,10,10,3045,SBIN
'''


def install_tick_map():
    """Point broker_orders at a temp symbol master and (re)load it. Returns the active patcher;
    call ``.stop()`` and :func:`clear_tick_map` in tearDown."""
    tmp = Path(tempfile.mkdtemp()) / 'nse_symbols.csv'
    tmp.write_text(MASTER)
    bo._TICK_MAP.clear()
    bo._TICK_MTIME = None
    p = patch.object(bo, '_tick_master_path', return_value=tmp)
    p.start()
    return p


def clear_tick_map():
    """Drop the in-memory tick map so one test's master never leaks into the next."""
    bo._TICK_MAP.clear()
    bo._TICK_MTIME = None
