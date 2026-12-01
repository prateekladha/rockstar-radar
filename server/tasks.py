"""One-shot task runner for CronJob-driven scheduling (Scanner Architecture v2 — P5).

Each responsibility of the in-process scheduler (server/scheduler.py) becomes a Kubernetes CronJob that
invokes `python -m server.tasks <name>`. Market-day-only tasks skip on NSE holidays/weekends via the
trading-calendar guard (`radar.utils.is_market_day`). The in-process scheduler and this CLI are
interchangeable and Helm-flag-gated (`cronJobs.enabled`): when CronJobs own the schedule, the scanner
runs with RADAR_SCHED=0. Behaviour is identical — these call the exact same functions.
"""
from __future__ import annotations

import sys

from radar.utils import is_market_day


def _registry() -> dict:
    """name -> (callable, market_day_only). Imported lazily so the CLI starts without side effects."""
    from .scheduler import (_daily_pnl_summary, _eod_cleanup, _reconcile_sims, _remind_logins,
                            _start_all_scanners, _supervise_scanners, _sweep_alerts, _sweep_journal)
    return {
        'remind-logins':  (_remind_logins, True),
        'start-scanners': (_start_all_scanners, True),
        'daily-pnl':      (_daily_pnl_summary, True),
        'eod-cleanup':    (_eod_cleanup, True),
        'supervise':      (_supervise_scanners, True),
        'sweep-alerts':   (_sweep_alerts, False),   # also runs evenings/weekends (practice sims)
        'sweep-journal':  (_sweep_journal, False),
        'reconcile-sims': (_reconcile_sims, False),
    }


def run(name: str, *, registry: dict | None = None, market_open: bool | None = None) -> int:
    """Run one task by name. Returns a process exit code. `registry`/`market_open` are injectable for
    tests. A market-day-only task on a non-trading day is a clean no-op (exit 0)."""
    reg = registry if registry is not None else _registry()
    if name not in reg:
        print(f'[tasks] unknown task {name!r}; known: {sorted(reg)}')
        return 2
    fn, market_only = reg[name]
    is_open = is_market_day() if market_open is None else market_open
    if market_only and not is_open:
        print(f'[tasks] {name}: not a trading day — skipping')
        return 0
    print(f'[tasks] running {name}')
    try:
        fn()
        return 0
    except Exception as e:   # a CronJob failure must be visible but isolated to this run
        print(f'[tasks] {name} FAILED: {type(e).__name__}: {e}')
        return 1


if __name__ == '__main__':
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else ''))
