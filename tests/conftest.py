"""Shared pytest configuration.

The live-order test suites (tests/test_place_auto_order.py and tests/test_live_e2e.py)
install their own cached symbol master explicitly in setUp/tearDown via
``tests.tick_fixture.install_tick_map``/``clear_tick_map``, so no global autouse
fixture is needed here.
"""
