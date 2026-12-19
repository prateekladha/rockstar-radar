"""Daily opportunities audit — persists what the radar flagged each day.

The live scanner holds state in memory; this records a durable, per-user daily trail of every
actionable opportunity (what, which side, best state reached, levels, score) so the user can later
review the day and see which signals they acted on. User actions live in the Order table; the
journal API joins the two.

Design Note: ACTIONABLE includes pre-signals (READY, BREAKOUT_PENDING) for progression tracking
and "almost" opportunity analysis. Many READY stocks never confirm, but recording them helps
answer: "How many watchlist candidates actually triggered?" and "Should I be more aggressive?"
For a cleaner journal, the UI can filter to show only CONFIRMED/RETEST_READY (actual trade signals).
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from radar.utils import now_ist

from .models import SignalLog, User

# States worth remembering (an actual actionable opportunity, not idle monitoring).
# RETEST_READY has highest priority as it represents double-confirmation (breakout + support held).
ACTIONABLE = {'CONFIRMED', 'RETEST_READY', 'BREAKOUT_PENDING', 'READY'}
_PRIORITY = {
    'READY': 1,              # Pre-signal: watching for breakout
    'BREAKOUT_PENDING': 2,   # Pre-signal: breaking through, candle not closed
    'CONFIRMED': 3,          # 1st confirmation: breakout + volume
    'RETEST_READY': 4        # 2nd confirmation: support held (BEST signal)
}


def _s(v):
    """Compact string for a String(16) journal column. Round off float dust and hard-cap the width:
    an unrounded 274.9100000000001 (18 chars) overflowed the 16-char ENTRY/STOP column (ORA-12899) and
    failed EVERY journal sweep — signal history stopped persisting and SQLAlchemy dumped the failing
    statement each tick (the log spam). 2 decimals is plenty for prices, R:R, RVOL and risk."""
    if v is None:
        return None
    try:
        v = str(round(float(v), 2))
    except (TypeError, ValueError):
        v = str(v)
    return v[:16]


def record_opportunities(db: Session, user_id: int, state: dict, strategy: str = 'ORB') -> None:
    """Upsert today's actionable opportunities for this user (dedup by symbol+side+strategy, keep the
    highest-priority state reached and the latest levels). `strategy` tags the row's origin (ORB | SMC)
    for the journal's 'via' column, and keeps an ORB and an SMC row for the same stock separate.
    Best-effort; never raises to the caller."""
    every = state.get('all') or []
    rows = [r for r in every if r.get('state') in ACTIONABLE]
    # A signal the engine has taken back says so on its feed row: state RETRACTED (the official candle did not
    # confirm the breakout) or retest_withdrawn (a provisional retest was withdrawn; the breakout stands).
    # `state['undone']`: feed rows the caller's filter dropped that may take a signal back - used ONLY to mark an
    # existing journal row, never to start one.
    undone = [r for r in every + list(state.get('undone') or [])
              if r.get('state') == 'RETRACTED' or r.get('retest_withdrawn')]
    if not rows and not undone:
        return
    day = now_ist().date().isoformat()
    # Keyed by (symbol, side, strategy) so an ORB and an SMC signal on the same stock never collide.
    existing = {(s.symbol, s.side, getattr(s, 'strategy', None) or 'ORB'): s for s in
                db.query(SignalLog).filter_by(user_id=user_id, day=day).all()}
    changed = False
    for r in rows:
        key = (r.get('symbol'), r.get('side'), strategy)
        state_name = r.get('state')
        prev = existing.get(key)
        if prev is None:
            db.add(SignalLog(
                user_id=user_id, day=day, symbol=r.get('symbol'), side=r.get('side'),
                state=state_name, score=r.get('score') or 0, strategy=strategy,
                entry=_s(r.get('entry')), stop=_s(r.get('stop')), target=_s(r.get('target')),
                net_rr=_s(r.get('net_rr')), rvol=_s(r.get('rvol')),
                qty=r.get('qty'), provisional=1 if r.get('provisional') else 0,
                note=r.get('reason'),
                timeline=[{'t': now_ist().strftime('%H:%M:%S'), 'event': state_name,
                           'detail': r.get('reason')}]))
            changed = True
        elif _PRIORITY.get(state_name, 0) > _PRIORITY.get(prev.state, 0):
            tl = list(prev.timeline or [])
            tl.append({'t': now_ist().strftime('%H:%M:%S'), 'event': state_name,
                       'detail': r.get('reason')})
            prev.state = state_name
            prev.score = max(prev.score or 0, r.get('score') or 0)
            prev.entry, prev.stop, prev.target = _s(r.get('entry')), _s(r.get('stop')), _s(r.get('target'))
            prev.net_rr, prev.rvol = _s(r.get('net_rr')), _s(r.get('rvol'))
            prev.provisional = 1 if r.get('provisional') else 0
            if prev.outcome in ('withdrawn', 'retracted'):
                prev.outcome = 'open'
            prev.timeline = tl
            changed = True
        elif state_name == prev.state and ((prev.provisional and not r.get('provisional'))
                                           or prev.outcome == 'withdrawn'):
            # Same state again, now on the OFFICIAL candle (or a real retest after a withdrawn one): the row was
            # written from the provisional bar - its levels and its "provisional" mark must follow the validated
            # signal, not stay as first seen.
            tl = list(prev.timeline or [])
            tl.append({'t': now_ist().strftime('%H:%M:%S'), 'event': state_name,
                       'detail': ('Official candle confirmed the signal. ' if not r.get('provisional') else '')
                                 + (r.get('reason') or '')})
            prev.entry, prev.stop, prev.target = _s(r.get('entry')), _s(r.get('stop')), _s(r.get('target'))
            prev.net_rr, prev.rvol = _s(r.get('net_rr')), _s(r.get('rvol'))
            prev.score = max(prev.score or 0, r.get('score') or 0)
            prev.provisional = 1 if r.get('provisional') else 0
            if prev.outcome == 'withdrawn':
                prev.outcome = 'open'
            prev.timeline = tl
            changed = True
    for r in undone:
        prev = existing.get((r.get('symbol'), r.get('side'), strategy))
        if prev is None:
            continue
        retracted = r.get('state') == 'RETRACTED'
        if retracted:
            mark, event = 'retracted', 'RETRACTED'
        elif prev.state == 'RETEST_READY' and r.get('state') != 'RETEST_READY':
            mark, event = 'withdrawn', 'RETEST_WITHDRAWN'      # the journalled retest is the one withdrawn
        else:
            continue
        if prev.outcome == mark:
            continue
        tl = list(prev.timeline or [])
        tl.append({'t': now_ist().strftime('%H:%M:%S'), 'event': event, 'detail': r.get('reason')})
        prev.outcome, prev.timeline = mark, tl
        changed = True
    if changed:
        db.commit()


def apply_prerequisite_filters(opportunities: list, user: User, strategy: str = 'ORB') -> tuple[list, int]:
    """Apply a user's pre-requisite filters to a list of opportunity dicts.

    Lives here (not in server.main) so the server-side journaling sweep AND the radar endpoints can
    share one implementation. Returns (filtered_opportunities, rejected_count). Best-effort / pure.
    """
    if not opportunities:
        return opportunities, 0
    if not user.settings:
        return opportunities, 0  # No settings = no filtering

    from radar.prerequisites import PrerequisiteConfig, PrerequisiteChecker
    import json as json_lib

    prereq_config = PrerequisiteConfig(
        min_rvol=user.settings.prereq_min_rvol or 1.0,
        rvol_enabled=bool(user.settings.prereq_rvol_enabled),
        min_liquidity_cr=user.settings.prereq_min_liquidity_cr,
        min_price=user.settings.prereq_min_price,
        max_price=user.settings.prereq_max_price,
        allowed_sectors=json_lib.loads(user.settings.prereq_allowed_sectors) if user.settings.prereq_allowed_sectors else None,
        blocked_symbols=json_lib.loads(user.settings.prereq_blocked_symbols) if user.settings.prereq_blocked_symbols else None,
    )
    if not prereq_config.rvol_enabled:
        return opportunities, 0

    checker = PrerequisiteChecker(prereq_config)
    filtered: list = []
    rejected = 0
    for opp in opportunities:
        symbol = opp.get('symbol', '')
        price = opp.get('price')
        if strategy == 'ORB':
            rvol = opp.get('rvol')
        else:
            # SMC (and anything else) is structure-based (order blocks / premium-discount zones), not a
            # momentum-RVOL breakout. Its only volume figure is a CUMULATIVE-since-open RVOL
            # (confluence.rvol_cum) that a mid-session scanner restart resets to ~0 — which silently
            # rejected EVERY SMC opportunity for the rest of the day via the min_rvol gate. So RVOL is
            # NOT a hard gate for SMC: it stays in the opportunity's confluence for display/ranking,
            # while price / liquidity / sector / blocked-symbol prereqs still apply. (Passed as None =>
            # unmeasurable => the only_unmeasurable keep-path below lets it through.)
            rvol = None
        liquidity_cr = None
        result = checker.check(symbol, {'rvol': rvol, 'price': price, 'liquidity_cr': liquidity_cr})
        # An unmeasurable (None) input isn't a failure — rejecting on it would empty the radar. Keep
        # the opportunity when every failed check is merely unmeasurable; reject only a real breach.
        unmeasurable = set()
        if rvol is None:
            unmeasurable.add('RVOL')
        if liquidity_cr is None:
            unmeasurable.add('Liquidity')
        only_unmeasurable = bool(result.failed_checks) and set(result.failed_checks) <= unmeasurable
        if result.passed or only_unmeasurable:
            filtered.append(opp)
        else:
            rejected += 1
    return filtered, rejected


# Journal an SMC setup only once it's high-conviction (so the journal isn't flooded with marginal
# order-block touches). Mirrors the default auto-trade SMC score gate.
SMC_JOURNAL_MIN_SCORE = 70


def _smc_journal_rows(smc: dict) -> list[dict]:
    """Map high-conviction SMC opportunities (score >= threshold, with a LONG/SHORT trade plan) to
    journal rows shaped like ORB rows. State is 'CONFIRMED' so they sit in the 'Tradeable only' view
    beside ORB confirmations; the 'via' tag (SMC) and the score tell them apart."""
    rows = []
    for o in (smc.get('opportunities') or []):
        try:
            score = int(o.get('score') or 0)
        except (TypeError, ValueError):
            continue
        if score < SMC_JOURNAL_MIN_SCORE:
            continue
        plan = o.get('trade') or {}
        side = plan.get('side')
        if side not in ('LONG', 'SHORT'):
            continue   # no tradeable plan (e.g. equilibrium zone) -> not journaled
        rows.append({'symbol': o.get('symbol'), 'side': side, 'state': 'CONFIRMED', 'score': score,
                     'entry': plan.get('entry'), 'stop': plan.get('stop'), 'target': plan.get('target'),
                     'net_rr': plan.get('rr'), 'rvol': None, 'provisional': 0,
                     'reason': o.get('note') or 'SMC order-block setup'})
    return rows


def sweep(db: Session) -> int:
    """Server-side opportunity journaling — records each user's actionable opportunities (ORB and SMC)
    to SignalLog on the scheduler's cadence, so the daily history is captured even when the user's
    browser is closed (the GET /api/radar journaling it replaces only ran while someone was polling).

    Read-only on the feed: uses scanners.effective_feed / scanners.smc_state, which NEVER start a
    scanner — it journals against whatever scanner is already running (started by the scheduler / order
    engine). ORB rows get the per-user prerequisite filter; SMC rows are gated by score. Returns the
    number of users whose journal advanced."""
    from . import scanners
    n = 0
    for user in db.query(User).all():
        try:
            if getattr(user, 'sim_enabled', 0):
                # Practice simulation: its feed is a replay, and signal_logs has no practice/real column (rows are
                # keyed user + day + stock + side), so journalling it would overwrite the day's REAL signal rows
                # with practice states and levels. The practice run keeps its own record (sim_signal_logs).
                continue
            cc, state = scanners.effective_feed(db, user)
            if cc is None or not state or state.get('offline'):
                continue
            advanced = False
            opps = state.get('all') or []
            if opps:
                filtered, _ = apply_prerequisite_filters(opps, user, 'ORB')
                # A retraction / withdrawn retest is recorded whatever the prerequisites say (the filter decides
                # what is journalled as an opportunity, not whether a journalled one was taken back).
                kept = {id(r) for r in filtered}
                undone = [r for r in opps if id(r) not in kept and (r.get('state') == 'RETRACTED' or r.get('retest_withdrawn'))]
                record_opportunities(db, user.id, {'all': filtered, 'undone': undone}, strategy='ORB')
                advanced = True
            # Also journal high-conviction SMC setups under a separate 'via' tag (read-only SMC state).
            try:
                smc_rows = _smc_journal_rows(scanners.smc_state(db, user))
                if smc_rows:
                    record_opportunities(db, user.id, {'all': smc_rows}, strategy='SMC')
                    advanced = True
            except Exception as e:   # SMC journaling must never break the ORB sweep
                print(f'[journal] SMC sweep skipped for user {user.id}: {type(e).__name__}: {e}')
            if advanced:
                n += 1
        except Exception as e:     # one user's failure must never stop the others
            db.rollback()
            print(f'[journal] sweep failed for user {user.id}: {type(e).__name__}: {e}')
    return n
