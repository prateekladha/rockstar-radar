"""Shared helpers that install the FYERS symbol master (tick sizes) for tests that drive the
REAL-money order path.

`server/broker_orders.py::_ensure_tick_sizes` deliberately never downloads under pytest (it returns
after a failed disk read when PYTEST_CURRENT_TEST is set), so on a clean runner `_TICK_MAP` is empty
and `tick_sizes_loaded()` is False. `order_engine._place_auto_order` therefore raises
BrokerUnavailable and returns None — which is exactly the AttributeError seen on `o.id`/`o.mode` in
CI run 49482924615. Live-path tests must install a symbol master first; these helpers do that without
touching the network.
"""
import tempfile
from pathlib import Path
from unittest.mock import patch

from server import broker_orders as bo

# Column 4 = tick size, column 9 = FYERS symbol (see broker_orders._parse_tick_map).
MASTER = '''1,RELIANCE INDUSTRIES,0,1,0.1,INE1,0915-1530,2026-11-06,,NSE:RELIANCE-EQ,10,10,2885,RELIANCE
2,VODAFONE IDEA,0,1,0.01,INE2,0915-1530,2026-11-06,,NSE:IDEA-EQ,10,10,14366,IDEA
3,MRF LTD,0,1,5.0,INE3,0915-1530,2026-11-06,,NSE:MRF-EQ,10,10,2277,MRF
4,STATE BANK,0,1,0.05,INE4,0915-1530,2026-11-06,,NSE:SBIN-EQ,10,10,3045,SBIN
5,EXAMPLE,0,1,0.05,INE5,0915-1530,2026-11-06,,NSE:X-EQ,10,10,1,X
'''


def install_tick_map():
    """Point the broker module at a temporary symbol master and actually LOAD it, so that
    `broker_orders.tick_sizes_loaded()` is True. Returns the list of patches to pass to
    `clear_tick_map`. Never reaches the network."""
    tmp = Path(tempfile.mkdtemp()) / 'nse_symbols.csv'
    tmp.write_text(MASTER, encoding='utf-8')
    p = patch.object(bo, '_tick_master_path', return_value=tmp)
    p.start()
    bo._TICK_MAP.clear()
    bo._TICK_MTIME = None
    bo._ensure_tick_sizes()
    assert bo.tick_sizes_loaded(), 'install_tick_map: symbol master did not load'
    return [p]


def clear_tick_map(patches):
    """Undo `install_tick_map` so a cached symbol master never leaks across tests. After this,
    `broker_orders.tick_sizes_loaded()` is False again."""
    for p in patches:
        p.stop()
    bo._TICK_MAP.clear()
    bo._TICK_MTIME = None
