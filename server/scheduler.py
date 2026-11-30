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


def _hhmm(dt) -> str:
    return dt.strftime('%H:%M')


def _is_trading_day(dt) -> bool:
    from radar.utils import is_market_day
    return is_market_day(dt.date())  # Mon-Fri OR a special session (e.g. Diwali Muhurat)


def _run_once(action: str, today: str) -> bool:
    if _done.get(action) == today:
        return False
    _done[action] = today
    _save_done()   # persist so a later restart/deploy won't re-fire this action today
    return True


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


def _daily_pnl_summary() -> None:
    """End-of-session P&L: a DM to each user's own Telegram (their alert bot) AND the roll-up to the
    owner's support Telegram. The per-user DM is independent of the support bot being provisioned."""
    db = SessionLocal()
    try:
        from .notifications import notify_daily_pnl, notify_user_daily_pnl
        n = notify_user_daily_pnl(db)
        notify_daily_pnl(db)
        print(f'[scheduler] daily P&L sent ({n} per-user DM{"s" if n != 1 else ""} + owner summary)')
    except Exception as e:
        print(f'[scheduler] daily P&L summary failed: {e}')
    finally:
        db.close()


def _eod_cleanup() -> None:
    """Session-end sweep: kill every lingering scanner process so none survives overnight holding its
    per-owner FYERS lock (a stale scanner blocks the next day's feed until it is manually killed)."""
    try:
        n = scanners.stop_all_scanner_processes()
        print(f'[scheduler] EOD cleanup: stopped {n} scanner process(es)')
    except Exception as e:
        print(f'[scheduler] EOD cleanup failed: {e}')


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


async def run_scheduler() -> None:
    print(f'[scheduler] on — login reminder {_REMIND_AT} IST, scanner start {_START_AT} IST (trading days)')
    while True:
        try:
            now = now_ist()
            today = now.date().isoformat()
            if _is_trading_day(now):
                hhmm = _hhmm(now)
                if hhmm >= _REMIND_AT and _run_once('remind', today):
                    await asyncio.to_thread(_remind_logins)
                if hhmm >= _START_AT and _run_once('start', today):
                    await asyncio.to_thread(_start_all_scanners)
                if hhmm >= _PNL_AT and _run_once('pnl', today):
                    await asyncio.to_thread(_daily_pnl_summary)
                if hhmm >= _EOD_CLEANUP_AT and _run_once('eod_cleanup', today):
                    await asyncio.to_thread(_eod_cleanup)
                # Supervisor: during market hours, keep scanners up (restart crashes) every few min.
                global _last_supervise_min
                if _START_AT <= hhmm <= _SUPERVISE_UNTIL:
                    cur_min = now.hour * 60 + now.minute
                    if _last_supervise_min is None or cur_min - _last_supervise_min >= _SUPERVISE_EVERY_MIN:
                        _last_supervise_min = cur_min
                        await asyncio.to_thread(_supervise_scanners)
            # Outside the trading-day guard on purpose: the practice simulation runs on weekends
            # and evenings, and the real gate is whether a scanner is up (see alerting.sweep).
            await asyncio.to_thread(_sweep_alerts)
            await asyncio.to_thread(_sweep_journal)
            await asyncio.to_thread(_reconcile_sims)
        except Exception as e:  # the loop must survive anything
            print(f'[scheduler] tick error: {e}')
        await asyncio.sleep(_TICK_SECONDS)
