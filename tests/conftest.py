"""Shared pytest fixtures for the live-order tests.

`server/broker_orders._ensure_tick_sizes` deliberately never reaches out to the network under
pytest (it returns as soon as it sees `PYTEST_CURRENT_TEST`). That means any test exercising the
LIVE branch of `server/order_engine._place_auto_order` must provide a cached FYERS symbol master
itself — otherwise the engine's guard `if not broker_orders.tick_sizes_loaded(): ... return None`
pauses every live entry and the tests crash on the None row
(`AttributeError: 'NoneType' object has no attribute 'id'` in tests/test_live_e2e.py and
`... 'mode'` in tests/test_place_auto_order.py).

This autouse fixture installs a temp symbol master for just those two modules, then drops it again
in finalization so one test's master never leaks into the next.
"""
import pytest

from tests.tick_fixture import clear_tick_map, install_tick_map

# Modules whose live-entry path needs the symbol master loaded (pytest's module __name__ drops the
# ``tests.`` prefix, so compare against the bare names).
_LIVE_TICK_MODULES = {'test_live_e2e', 'test_place_auto_order'}


@pytest.fixture(autouse=True)
def _live_symbol_master(request):
    name = getattr(request.node, 'module', None) and getattr(request.node.module, '__name__', '')
    if name not in _LIVE_TICK_MODULES:
        yield
        return
    patcher = install_tick_map()
    try:
        yield
    finally:
        patcher.stop()
        clear_tick_map()
