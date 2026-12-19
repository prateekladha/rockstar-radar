"""Market-open scheduler — starts each household's scanner on trading mornings.

SEBI requires a manual broker login every trading day (programmatic token refresh is disabled for
FYERS/Zerodha/etc.), so the scanner can only run once the user has logged in that day. On trading
days (Mon–Fri IST) this:
  * ~08:30 — reminds households that still need today's login (so they log in before the open), and
  * ~09:08 — starts the live scanner for every household that HAS logged in today.

Runs as a single background asyncio task inside the FastAPI app. Best-effort and idempotent: a
per-day guard keeps each action to once, and per-household errors never stop the others. The lazy
path in scanners.radar_state also starts the scanner on demand when the user opens the app.

Env knobs (optional): RADAR_SCHED_REMIND_HHMM (default 08:30), RADAR_SCHED_START_HHMM (09:08),
RADAR_SCHED=0 to disable.
"""
from __future__ import annotations
import asyncio
import json
import os

from radar.utils import ROOT, now_ist

from . import scanners
from .db import SessionLocal

_REMIND_AT = os.environ.get('RADAR_SCHED_REMIND_HHMM', '08:30')
_START_AT = os.environ.get('RADAR_SCHED_START_HHMM', '09:08')
_PNL_AT = os.environ.get('RADAR_SCHED_PNL_HHMM', '15:35')
_SUPERVISE_UNTIL = os.environ.get('RADAR_SCHED_SUPERVISE_UNTIL_HHMM', '15:35')
_SUPERVISE_EVERY_MIN = int(os.environ.get('RADAR_SCHED_SUPERVISE_EVERY_MIN', '2'))
# After the supervisor stops (so it won't just restart them), kill any lingering scanner processes so
# none survives overnight holding its per-owner FYERS lock and blocks tomorrow's feed.
_EOD_CLEANUP_AT = os.environ.get('RADAR_SCHED_EOD_CLEANUP_HHMM', '15:40')
# Daily bars are final a while after the close; refresh the swing momentum list then.
_SWING_AT = os.environ.get('RADAR_SCHED_SWING_HHMM', '16:15')
# Users' own swing orders (server/swing_orders.py): expire / place live delivery orders / read fills, every few
# minutes in this window on trading days. A pass with no open swing orders is one cheap query.
_SWING_EXEC_FROM = os.environ.get('RADAR_SCHED_SWING_EXEC_HHMM', '09:20')
_SWING_EXEC_UNTIL = os.environ.get('RADAR_SCHED_SWING_EXEC_UNTIL_HHMM', '15:35')
_SWING_EXEC_EVERY_MIN = int(os.environ.get('RADAR_SCHED_SWING_EXEC_EVERY_MIN', '3'))
# Loop period. Also the worst-case delay between a signal appearing on the radar and the Telegram
# alert going out; well inside a 5-minute bar. Every other action is day- or minute-gated, so a
# faster tick only affects alert latency.
_TICK_SECONDS = int(os.environ.get('RADAR_ALERT_SWEEP_SEC', '20'))
# action -> last YYYY-MM-DD it ran. PERSISTED to disk so the once-per-day guard survives process
# restarts/deploys — otherwise every deploy after 15:35 re-sends the daily P&L (and a deploy after
# 08:30/09:08 re-fires the login reminder / scanner start).
_DONE_PATH = ROOT / 'data' / 'scheduler_done.json'


def _load_done() -> dict[str, str]:
    try:
        d = json.loads(_DONE_PATH.read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _save_done() -> None:
    try:
        _DONE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _DONE_PATH.write_text(json.dumps(_done), encoding='utf-8')
    except OSError:
        pass


_done: dict[str, str] = _load_done()
_last_supervise_min: int | None = None
_last_supervise_day: str | None = None
# A once-a-day job is marked done only AFTER it succeeded. A failed run is tried again the same day, at most
# _DAILY_MAX_TRIES times and not sooner than _DAILY_RETRY_SECONDS apart.
_DAILY_MAX_TRIES = 3
_DAILY_RETRY_SECONDS = 120
_tries: dict[str, tuple] = {}       # action -> (day, attempts, monotonic time of the last attempt)


def _hhmm(dt) -> str:
    return dt.strftime('%H:%M')


def _is_trading_day(dt) -> bool:
    from radar.utils import is_market_day
    return is_market_day(dt.date())  # Mon-Fri OR a special session (e.g. Diwali Muhurat)


def _run_once(action: str, today: str) -> bool:
    """Is this once-a-day action due now? It no longer marks the action done: the caller does that with
    _mark_done once the job has succeeded, so a job that failed is tried again (capped, spaced out)."""
    import time
    if _done.get(action) == today:
        return False
    day, n, last = _tries.get(action, (today, 0, 0.0))
    if day != today:
        n, last = 0, 0.0
    if n >= _DAILY_MAX_TRIES or (n and time.monotonic() - last < _DAILY_RETRY_SECONDS):
        return False
    _tries[action] = (today, n + 1, time.monotonic())
    return True


def _mark_done(action: str, today: str) -> None:
    _done[action] = today
    _save_done()   # persist so a later restart/deploy won't re-fire this action today


async def _run_daily(action: str, today: str, fn) -> None:
    """Run a once-a-day job off the loop and mark it done only if it succeeded (it did not raise and did
    not return False). A failure is printed with how many tries are left."""
    ok = False
    try:
        ok = (await asyncio.to_thread(fn)) is not False
    except Exception as e:
        print(f'[scheduler] {action} failed: {type(e).__name__}: {e}')
    if ok:
        _mark_done(action, today)
        return
    n = _tries.get(action, (today, 0, 0.0))[1]
    left = max(0, _DAILY_MAX_TRIES - n)
    print(f'[scheduler] {action} did NOT complete (try {n} of {_DAILY_MAX_TRIES}); '
          + (f'retrying in about {_DAILY_RETRY_SECONDS // 60} min' if left else 'giving up for today'))


def _calendar_check(today) -> None:
    """One loud line a day while the official NSE holiday list for this year / next week's year is missing."""
    from radar.utils import holiday_table_gap
    year = holiday_table_gap(today)
    if year is not None:
        print(f'[scheduler] WARNING holiday calendar: the official NSE {year} holiday list is NOT loaded; '
              f'an unlisted market holiday would be treated as a normal session (radar/utils.py _HOLIDAYS)')


def _remind_logins() -> None:
    """Nudge users that still need today's SEBI-mandated broker login before the open — via their
    Telegram (if they gave one), with the site link."""
    db = SessionLocal()
    try:
        conns = scanners.connected_brokers(db)
        need = [c for c in conns if not scanners._token_is_fresh_today(c)]
        sent = 0
        try:
            from .notifications import remind_reconnect
            sent = remind_reconnect(db, need)
        except Exception as e:
            print(f'[scheduler] reconnect reminders failed: {e}')
        print(f'[scheduler] login reminder: {len(need)}/{len(conns)} need login; {sent} Telegram sent')
    finally:
        db.close()


def _daily_pnl_summary() -> bool:
    """End-of-session P&L: a DM to each user's own Telegram (their alert bot) AND the roll-up to the
    owner's support Telegram. The per-user DM is independent of the support bot being provisioned."""
    db = SessionLocal()
    today = now_ist().date().isoformat()
    ok = True
    try:
        from .notifications import notify_daily_pnl, notify_user_daily_pnl
        # Two independent halves, each remembered on its own: a retry after the owner summary failed must not
        # send every user their DM a second time.
        if _done.get('pnl_users') != today:
            try:
                # Each delivered DM is remembered (persisted with the done state, key pnl_dm:<user id>) so a retry
                # never sends a user their DM twice; one user's failure does not stop the others.
                sent_ids = {int(k.split(':', 1)[1]) for k, v in _done.items() if k.startswith('pnl_dm:') and v == today}
                failed: list = []
                n = notify_user_daily_pnl(db, skip=sent_ids, on_sent=lambda uid: _mark_done(f'pnl_dm:{uid}', today),
                                          failed=failed)
                print(f'[scheduler] daily P&L: {n} per-user DM{"s" if n != 1 else ""} sent')
                if failed:
                    ok = False
                    print(f'[scheduler] daily P&L per-user DMs NOT sent to user(s) {failed}')
                else:
                    _mark_done('pnl_users', today)
            except Exception as e:
                ok = False
                print(f'[scheduler] daily P&L per-user DMs failed: {type(e).__name__}: {e}')
        if _done.get('pnl_owner') != today:
            try:
                if notify_daily_pnl(db) is False:
                    ok = False
                    print('[scheduler] daily P&L owner summary was NOT delivered')
                else:
                    _mark_done('pnl_owner', today)
                    print('[scheduler] daily P&L: owner summary done')
            except Exception as e:
                ok = False
                print(f'[scheduler] daily P&L owner summary failed: {type(e).__name__}: {e}')
    except Exception as e:
        ok = False
        print(f'[scheduler] daily P&L summary failed: {e}')
    finally:
        db.close()
    return ok


def _eod_cleanup() -> bool | None:
    """Session-end sweep: kill every lingering scanner process so none survives overnight holding its
    per-owner FYERS lock (a stale scanner blocks the next day's feed until it is manually killed)."""
    try:
        n = scanners.stop_all_scanner_processes()
        print(f'[scheduler] EOD cleanup: stopped {n} scanner process(es)')
    except Exception as e:
        print(f'[scheduler] EOD cleanup failed: {e}')
        return False


def _start_all_scanners() -> None:
    db = SessionLocal()
    try:
        conns = scanners.connected_brokers(db)
        ok = skipped = 0
        for c in conns:
            try:
                if scanners.start_for_household(db, c):
                    ok += 1
                else:
                    skipped += 1   # no fresh token yet — awaiting today's login
            except Exception as e:
                print(f'[scheduler] scanner start failed (conn {c.id}): {e}')
        print(f'[scheduler] market-open: {ok} scanning, {skipped} awaiting today\'s login')
    finally:
        db.close()


def _sweep_alerts() -> None:
    """Push Telegram alerts for newly-fired signals. Deliberately not tied to market hours: the
    gate is whether a scanner is actually running (so the practice simulation can be rehearsed at
    any hour, and a live sweep simply finds nothing once the session ends)."""
    db = SessionLocal()
    try:
        from .alerting import sweep
        n = sweep(db)
        if n:
            print(f'[alerts] sent {n} signal alert(s)')
    except Exception as e:
        print(f'[alerts] sweep error: {e}')
    finally:
        db.close()


def _sweep_journal() -> None:
    """Record each user's actionable opportunities to the daily history, server-side — so the journal
    is complete even when no browser is open. Read-only on the feed (never starts a scanner); mirrors
    what GET /api/radar used to journal on poll."""
    db = SessionLocal()
    try:
        from .journaling import sweep
        sweep(db)
    except Exception as e:
        print(f'[journal] sweep error: {e}')
    finally:
        db.close()


def _reconcile_sims() -> None:
    """Fail simulations orphaned by a pod restart. Sims are claimed and run by the sim-worker pod; if it
    dies mid-run the row is left stuck non-terminal, so this fails it once its heartbeat goes stale.
    Cheap indexed query, usually a no-op; runs here (scanner = singleton) so there's exactly one
    reconciler, no races. (Lives in the scanner's scheduler, not the worker, so it also recovers runs
    orphaned by the worker itself dying.)"""
    db = SessionLocal()
    try:
        from .sim_controller import reconcile_orphaned_runs
        n = reconcile_orphaned_runs(db)
        if n:
            print(f'[sim] reconciled {n} orphaned run(s) -> failed')
    except Exception as e:
        print(f'[sim] reconcile error: {e}')
    finally:
        db.close()


def _supervise_scanners() -> None:
    """Auto-restart any scanner that should be running but isn't (crashed/OOM) — but never one that
    runtime-failed auth (start_for_broker skips those until the user re-logs in). Quiet unless it acts."""
    db = SessionLocal()
    try:
        restarted = 0
        for c in scanners.connected_brokers(db):
            try:
                cc = scanners._scanners.get(f'u{c.user_id}')
                was_running = bool(cc and cc.scanner_status()['running'])
                if not was_running and scanners.start_for_broker(db, c):
                    restarted += 1
            except Exception as e:
                print(f'[scheduler] supervise failed (conn {c.id}): {e}')
        if restarted:
            print(f'[scheduler] supervisor restarted {restarted} scanner(s)')
    finally:
        db.close()


_bg_tasks: set = set()
_swing = {'ok_day': None, 'last_try': 0.0, 'running': False, 'runs_day': None, 'runs': 0}
_SWING_MAX_FULL_RUNS = 3     # per day: each full run is ~500 market-data requests on a borrowed login
_SWING_RETRY_SECONDS = 20 * 60


def _swing_due(today: str) -> bool:
    """Run the swing refresh once a day after the close - and, if it did not succeed (no broker login yet,
    a restart mid-run), try again every 20 minutes for the rest of the evening."""
    import time
    if _swing['runs_day'] != today:
        _swing['runs_day'], _swing['runs'] = today, 0
    if _swing['running'] or _swing['ok_day'] == today or _swing['runs'] >= _SWING_MAX_FULL_RUNS \
            or time.time() - _swing['last_try'] < _SWING_RETRY_SECONDS:
        return False
    _swing['running'], _swing['last_try'] = True, time.time()
    return True


def _swing_refresh(today: str) -> None:
    """Refresh the swing momentum list and its paper portfolio (server/swing.py). Never raises."""
    from . import swing
    from .db import SessionLocal
    db = SessionLocal()
    try:
        latest = swing._get(db, 'latest') or {}
        if latest.get('day') == swing.final_day_cutoff() and latest.get('complete'):
            _swing['ok_day'] = today              # already done for today (an admin's run, or before a restart)
            return
        out = swing.refresh(db, strict=True)
        if out.get('ok'):
            _swing['ok_day'] = today
        elif not (out.get('busy') or out.get('no_bar')):
            _swing['runs'] += 1                    # a full run that did not complete counts toward the cap
        print(f"[scheduler] swing refresh: {out.get('message') or ('list for ' + str(out.get('day')))}")
    except Exception as e:
        _swing['runs'] += 1                        # a run that blew up counts toward the cap too
        print(f'[scheduler] swing refresh failed: {type(e).__name__}: {e}')
    finally:
        _swing['running'] = False
        db.close()


_swing_exec = {'running': False, 'last_min': None}
_PIPELINE_ALERT_EVERY_SECONDS = int(os.environ.get('RADAR_PIPELINE_ALERT_EVERY_SEC', '60'))
_pipeline = {'last': 0.0, 'running': False}


def _pipeline_alerts() -> None:
    """P3 pipeline health alerts (server/pipeline_alerts.py): feed / scanner / order engine / capture checks,
    debounced, deduplicated, sent to the users' own bots. Never raises."""
    try:
        db = SessionLocal()
        try:
            from .pipeline_alerts import run_once
            run_once(db)
        finally:
            db.close()
    except Exception as e:
        print(f'[pipeline-alerts] error: {type(e).__name__}: {e}')
    finally:
        _pipeline['running'] = False


def _pipeline_alerts_due() -> bool:
    """At most one check at a time, every _PIPELINE_ALERT_EVERY_SECONDS. Runs as a background task: a slow
    check never holds up the scheduler's own loop (signal alerts, journal, supervisor)."""
    import time
    if _pipeline['running'] or time.monotonic() - _pipeline['last'] < _PIPELINE_ALERT_EVERY_SECONDS:
        return False
    _pipeline['running'], _pipeline['last'] = True, time.monotonic()
    return True


def _swing_exec_due(now) -> bool:
    if _swing_exec['running']:
        return False
    cur = now.hour * 60 + now.minute
    if _swing_exec['last_min'] is not None and 0 <= cur - _swing_exec['last_min'] < _SWING_EXEC_EVERY_MIN:
        return False
    _swing_exec['running'], _swing_exec['last_min'] = True, cur
    return True


def _swing_execute() -> None:
    """One pass of the users' swing order execution (expire, place live CNC orders, sync fills). Never raises.
    Cross-pod exclusivity is the 'swing-exec' lease inside run_execution."""
    from . import swing_orders
    db = SessionLocal()
    try:
        out = swing_orders.run_execution(db)
        if any(out.get(k) for k in ('expired', 'sent', 'synced')):
            print(f'[scheduler] swing orders: {out}')
    except Exception as e:
        print(f'[scheduler] swing orders failed: {type(e).__name__}: {e}')
    finally:
        _swing_exec['running'] = False
        db.close()


async def run_scheduler() -> None:
    print(f'[scheduler] on — login reminder {_REMIND_AT} IST, scanner start {_START_AT} IST (trading days)')
    while True:
        try:
            now = now_ist()
            today = now.date().isoformat()
            if _done.get('calendar_check') != today:      # every day, trading or not: one loud line
                _calendar_check(now.date())
                _mark_done('calendar_check', today)
            if _is_trading_day(now):
                hhmm = _hhmm(now)
                if hhmm >= _REMIND_AT and _run_once('remind', today):
                    await _run_daily('remind', today, _remind_logins)
                if hhmm >= _START_AT and _run_once('start', today):
                    await _run_daily('start', today, _start_all_scanners)
                if hhmm >= _PNL_AT and _run_once('pnl', today):
                    await _run_daily('pnl', today, _daily_pnl_summary)
                if hhmm >= _EOD_CLEANUP_AT and _run_once('eod_cleanup', today):
                    await _run_daily('eod_cleanup', today, _eod_cleanup)
                if hhmm >= _SWING_AT and _swing_due(today):
                    t = asyncio.create_task(asyncio.to_thread(_swing_refresh, today))   # long: don't hold the loop
                    _bg_tasks.add(t); t.add_done_callback(_bg_tasks.discard)   # keep a reference until it ends
                if _SWING_EXEC_FROM <= hhmm <= _SWING_EXEC_UNTIL and _swing_exec_due(now):
                    t = asyncio.create_task(asyncio.to_thread(_swing_execute))     # broker calls: off the loop
                    _bg_tasks.add(t); t.add_done_callback(_bg_tasks.discard)
                # Supervisor: during market hours, keep scanners up (restart crashes) every few min.
                global _last_supervise_min, _last_supervise_day
                if _START_AT <= hhmm <= _SUPERVISE_UNTIL:
                    cur_min = now.hour * 60 + now.minute
                    # The minute counter restarts every day: yesterday's last run (e.g. 15:34 = 934) must not
                    # hold today's supervision off until that minute comes round again.
                    if _last_supervise_day != today or _last_supervise_min is None \
                            or cur_min - _last_supervise_min >= _SUPERVISE_EVERY_MIN:
                        _last_supervise_min, _last_supervise_day = cur_min, today
                        await asyncio.to_thread(_supervise_scanners)
                if _pipeline_alerts_due():                    # own trading-hours window inside; never blocks
                    t = asyncio.create_task(asyncio.to_thread(_pipeline_alerts))
                    _bg_tasks.add(t); t.add_done_callback(_bg_tasks.discard)
            # Outside the trading-day guard on purpose: the practice simulation runs on weekends
            # and evenings, and the real gate is whether a scanner is up (see alerting.sweep).
            await asyncio.to_thread(_sweep_alerts)
            await asyncio.to_thread(_sweep_journal)
            await asyncio.to_thread(_reconcile_sims)
        except Exception as e:  # the loop must survive anything
            print(f'[scheduler] tick error: {e}')
        await asyncio.sleep(_TICK_SECONDS)
