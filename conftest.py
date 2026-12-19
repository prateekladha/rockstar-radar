"""Put the repo root on sys.path so `import radar` / `import server` work when pytest collects the
tests from tests/ (pytest's default import mode doesn't add the rootdir)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _decision_log_drained():
    """The decision log writes from a background thread on a real (non in-memory) database: let it finish before
    the next test starts, so one test's queued rows never run under another test's patches."""
    yield
    try:
        from server import decision_log
        decision_log.flush(10)
    except Exception:
        pass
