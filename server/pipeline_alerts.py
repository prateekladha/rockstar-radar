"""Pipeline health ALERTS (Scanner Architecture v2 - P3 / "pipeline health observability").

The pipeline-health line on the radar (server/routers/pipeline.py) only helps someone who is looking at it.
This pushes the same kind of fact to Telegram when a stage of the pipeline breaks during market hours:

  scanner_down      a broker owner logged in today, but their scanner process is not running
  feed_stale        the scanner runs but ~every stock has had no tick for a while (websocket dark)
  not_ticking       the scanner runs but under half of its stocks have ever had a tick
  anchors_missing   after 09:35, fewer than 90% of the stocks have their opening range
  halted            the scanner stopped itself: broker login expired / daily API limit / data permission
  not_alive         the scanner's "alive" stamp stopped moving (the process is hung or gone)
  engine_lease      no order engine holds the lease: open positions are not being managed
  tick_capture      today's tick log has stopped growing (P1 capture failing - a restart could not resume)
  snapshots         the engine-state snapshots stopped (P2 fidelity gate data missing for the day)

No spam, by construction:
  * a condition must be seen on two checks at least 60 s apart before anyone is told (a blip is not news);
  * one message when it starts, one reminder an hour if it is still on, one "recovered" when it clears;
  * at most MAX_PER_DAY messages per recipient per day; state is kept on disk so a restart does not re-send.

Runs from the scanner pod's scheduler (the pod that owns the scanners, the PVC and the scheduler), on trading
days, 09:16-15:25 IST. Read-only on the scanners (never starts one, never calls the broker). Delivery: a
user's findings go to that user's OWN alert bot (AlertConfig); findings about the whole platform (order engine,
tick capture) go to the owner's support bot when it is configured, and to every user who is trading today.
RADAR_PIPELINE_ALERTS=0 turns it off.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from radar.utils import ROOT, now_ist

CONFIRM_SECONDS = 60          # a condition must persist this long (two checks) before it is reported
REMIND_SECONDS = 60 * 60      # an ongoing condition is repeated at most this often
MAX_PER_DAY = 20              # per recipient per day, all conditions together (a 'Recovered' always goes out)
SCANNER_CALL_TIMEOUT = 4.0    # seconds for one scanner's state read; a hung scanner counts as 'unknown'
WINDOW = ('09:16', '15:25')   # IST, trading days only
_STATE_PATH = ROOT / 'data' / 'pipeline_alerts.json'

_TEXT = {
    'scanner_down': 'Your scanner is not running although you are logged in to the broker today. The platform '
                    'restarts it by itself within a few minutes; if this stays, open the radar.',
    'feed_stale': 'Your live market feed has gone quiet: almost no stock has had a price for a while. No new '
                  'signals can form until it is back.',
    'not_ticking': 'Your scanner is running but most of its stocks have never had a live price today.',
    'anchors_missing': 'Many stocks still have no opening range. Stocks without one cannot signal.',
    'halted': 'Your scanner stopped itself: {reason}',
    'not_alive': 'Your scanner has stopped responding (no heartbeat for {age}s).',
    'engine_lease': 'No order engine is running: open positions are not being managed (stops, targets, '
                    'square-off). Check the order-engine pod.',
    'tick_capture': "Today's tick log has not grown for {age}s. A scanner restart now could not resume the "
                    'session from it.',
    'snapshots': 'The engine-state snapshots for {scanner} stopped {age}s ago (the daily replay check will '
                 'have a hole).',
}


@dataclass(frozen=True)
class Finding:
    key: str                  # condition id, unique per recipient scope, e.g. "feed_stale:u3"
    kind: str                 # one of _TEXT
    user_id: int | None       # None = about the whole platform
    text: str


def _tickstore_dir() -> Path:
    return Path(os.environ.get('RADAR_TICKSTORE_DIR') or (ROOT / 'data' / 'tickstore'))


def _age_seconds(path: Path, now_ts: float) -> float | None:
    try:
        return now_ts - path.stat().st_mtime
    except OSError:
        return None


def _in_window(now) -> bool:
    try:
        from radar.utils import is_market_day
        if not is_market_day(now.date()):
            return False
    except Exception:
        if now.weekday() >= 5:
            return False
    hhmm = now.strftime('%H:%M')
    return WINDOW[0] <= hhmm <= WINDOW[1]


def scanner_findings(owner_id: int, running: bool, state: dict | None, health: dict | None,
                     alive_age: float | None, snap_age: float | None, now, snapshot_every: int) -> list:
    """What is wrong with one owner's scanner, from what can be read without touching it. Pure."""
    sid = f'u{owner_id}'
    out = []

    def add(kind, **kw):
        out.append(Finding(f'{kind}:{sid}', kind, owner_id, _TEXT[kind].format(scanner=sid, **kw)))

    health = health or {}
    try:                                   # a flag written before today's session is not about today
        from radar.health import health_at
        from radar.utils import market_dt
        at = health_at(health)
        if at is not None and at < market_dt(now.date(), '09:00'):
            health = {}
    except Exception:
        pass
    if health.get('need_login') or health.get('rate_limited') or (state or {}).get('halted'):
        reason = health.get('reason') or (state or {}).get('feed_health') or 'see the radar for the reason.'
        add('halted', reason=str(reason)[:200])
        return out
    if not running:
        add('scanner_down')
        return out
    st = state or {}
    if st.get('offline'):
        return out                         # starting / warming up: the supervisor and the radar cover it
    if st.get('session_closed'):
        return out
    rows = st.get('all') or []
    monitored = st.get('monitored') or len(rows)
    if rows and sum(1 for r in rows if r.get('stale')) / len(rows) >= 0.9:
        add('feed_stale')
    elif monitored and (st.get('received_ticks') or 0) < 0.5 * monitored and now.strftime('%H:%M') >= '09:20':
        add('not_ticking')
    if monitored and now.strftime('%H:%M') >= '09:35' and (st.get('anchors_ready') or 0) < 0.9 * monitored:
        add('anchors_missing')
    if alive_age is not None and alive_age > 90:
        add('not_alive', age=int(alive_age))
    if snap_age is not None and snap_age > 2 * snapshot_every + 120:
        add('snapshots', age=int(snap_age))
    return out


def platform_findings(lease_ok: bool, tick_age: float | None, capture_on: bool) -> list:
    """Findings about the whole platform. Pure."""
    out = []
    if not lease_ok:
        out.append(Finding('engine_lease', 'engine_lease', None, _TEXT['engine_lease']))
    if capture_on and tick_age is not None and tick_age > 180:
        out.append(Finding('tick_capture', 'tick_capture', None, _TEXT['tick_capture'].format(age=int(tick_age))))
    return out


def _call_with_timeout(fn, timeout: float):
    """(True, fn()) or (False, None) when it raised or took longer than `timeout`. Runs on a daemon thread, so
    a call that never returns can neither block the check nor keep the process from exiting."""
    import threading
    box = {}

    def run():
        try:
            box['v'] = fn()
        except Exception:
            box['e'] = True
    t = threading.Thread(target=run, name='pipeline-alert-read', daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive() or 'e' in box:
        return False, None
    return True, box.get('v')


def collect(db, now) -> tuple[list, list]:
    """(findings, user ids trading today). Read-only."""
    from . import scanners
    from radar.health import read_health
    from .models import EngineLease
    now_ts = now.timestamp()
    day = now.date().isoformat()
    root = _tickstore_dir()
    capture_on = os.environ.get('RADAR_TICK_CAPTURE') == '1'
    snapshots_on = os.environ.get('RADAR_STATE_SNAPSHOT') == '1'
    snap_every = int(os.environ.get('RADAR_STATE_SNAPSHOT_SECONDS') or 300)
    findings, trading = [], []
    for c in scanners.connected_brokers(db):
        try:
            if not scanners._token_is_fresh_today(c):
                continue
        except Exception:
            continue
        owner = c.user_id
        trading.append(owner)
        sid = f'u{owner}'
        cc = scanners._scanners.get(sid)
        ok, st = (True, None) if cc is None else _call_with_timeout(cc.scanner_status, SCANNER_CALL_TIMEOUT)
        if not ok:
            continue                       # cannot tell right now: no finding either way (never a false alarm)
        running = bool(st and st.get('running'))
        state = None
        if running:
            ok, state = _call_with_timeout(cc.live_state, SCANNER_CALL_TIMEOUT)
            if not ok or not isinstance(state, dict):
                state = {'offline': True}  # unknown: scanner_findings stays quiet about it
        alive_age = _age_seconds(root / 'alive' / f'{day}_{sid}', now_ts) if (capture_on and running) else None
        snap_age = None
        if snapshots_on and running and not (state or {}).get('offline'):
            d = root / 'snapshots' / day
            try:
                newest = max((p for p in d.glob(f'*_{sid}.json')), key=lambda p: p.stat().st_mtime, default=None)
            except OSError:
                newest = None
            snap_age = _age_seconds(newest, now_ts) if newest is not None else None
        findings += scanner_findings(owner, running, state, read_health(sid), alive_age, snap_age, now, snap_every)
    lease = db.get(EngineLease, 'order-engine')
    lease_ok = bool(lease is not None and lease.expires_at and lease.expires_at > datetime.utcnow())
    tick_age = _age_seconds(root / 'ticks' / f'{day}.ndjson', now_ts) if trading else None
    findings += platform_findings(lease_ok, tick_age, capture_on and bool(trading))
    return findings, trading


class Debouncer:
    """Turns the findings of successive checks into messages: confirm, remind, recover, cap. State is a
    plain dict (persisted as JSON by the caller)."""

    def __init__(self, state: dict | None = None):
        self.state = state if isinstance(state, dict) else {}

    def step(self, findings: list, now, recipients_for) -> list:
        """Returns [(recipient, text)]. `recipients_for(finding) -> list of recipient keys`."""
        day = now.date().isoformat()
        if self.state.get('day') != day:
            self.state = {'day': day, 'open': {}, 'sent': {}}
        open_ = self.state.setdefault('open', {})
        sent = self.state.setdefault('sent', {})
        ts = now.timestamp()
        out = []

        def emit(recips, text, always=False) -> list:
            got = []
            for r in recips:
                if sent.get(r, 0) >= MAX_PER_DAY and not always:
                    continue
                sent[r] = sent.get(r, 0) + 1
                out.append((r, text))
                got.append(r)
            return got

        seen = set()
        for f in findings:
            seen.add(f.key)
            rec = open_.get(f.key)
            if rec is None:
                open_[f.key] = {'first': ts, 'alerted': None, 'told': [], 'kind': f.kind, 'user_id': f.user_id}
                continue
            rec['kind'], rec['user_id'] = f.kind, f.user_id
            if rec['alerted'] is None:
                if ts - rec['first'] >= CONFIRM_SECONDS:
                    rec['alerted'] = ts       # confirmed (even if every recipient is capped: no retry storm)
                    rec['told'] = sorted(set(rec.get('told') or []) | set(emit(recipients_for(f), '⚠️ ' + f.text)))
            elif ts - rec['alerted'] >= REMIND_SECONDS:
                rec['alerted'] = ts
                rec['told'] = sorted(set(rec.get('told') or []) | set(emit(recipients_for(f), '⚠️ Still: ' + f.text)))
        for key in [k for k in open_ if k not in seen]:
            rec = open_.pop(key)
            told = rec.get('told') or []
            if told:
                # Only to those who were told it started - and always, past the cap: it closes an alert that WAS
                # sent (so recoveries can never outnumber alerts), and a swallowed "recovered" would leave the
                # recipient believing the problem is still on.
                emit(told, f"✅ Recovered: {_LABEL.get(rec.get('kind'), rec.get('kind'))}.", always=True)
        return out


_LABEL = {'scanner_down': 'your scanner is running again', 'feed_stale': 'live prices are flowing again',
          'not_ticking': 'live prices are flowing again', 'anchors_missing': 'opening ranges are in',
          'halted': 'your scanner is scanning again', 'not_alive': 'your scanner is responding again',
          'engine_lease': 'an order engine is running again', 'tick_capture': 'the tick log is growing again',
          'snapshots': 'engine-state snapshots are being written again'}


def _load_state() -> dict:
    try:
        return json.loads(_STATE_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE_PATH.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(state), encoding='utf-8')
        os.replace(tmp, _STATE_PATH)
    except OSError:
        pass


def _deliver(db, recipient: str, text: str) -> bool:
    """recipient 'u<id>' -> that user's own bot; 'support' -> the owner's support bot."""
    from .notifications import _dispatch_telegram, _site, _support_chat, _support_token
    body = f'<b>Rockstar Radar - pipeline</b>\n{text}\n👉 {_site()}/radar'
    if recipient == 'support':
        token, chat = _support_token(), _support_chat()
        if token and chat:
            _dispatch_telegram(body, token, chat)
            return True
        return False
    from .crypto import decrypt
    from .models import AlertConfig
    cfg = db.query(AlertConfig).filter_by(user_id=int(recipient[1:])).first()
    if cfg is None:
        return False
    token = decrypt(cfg.telegram_token_enc)
    chat = (cfg.telegram_chat_id or '').strip()
    if not token or not chat:
        return False
    _dispatch_telegram(body, token, chat)
    return True


_debouncer: Debouncer | None = None


def run_once(db, now=None, deliver=None) -> list:
    """One check: collect, debounce, deliver. Returns the [(recipient, text)] sent. Never raises."""
    global _debouncer
    now = now or now_ist()
    if os.environ.get('RADAR_PIPELINE_ALERTS', '1') == '0' or not _in_window(now):
        return []
    try:
        findings, trading = collect(db, now)
    except Exception as e:
        print(f'[pipeline-alerts] check failed: {type(e).__name__}: {e}')
        return []
    if _debouncer is None:
        _debouncer = Debouncer(_load_state())

    def recipients_for(f: Finding) -> list:
        if f.user_id is not None:
            return [f'u{f.user_id}']
        return ['support'] + [f'u{u}' for u in sorted(set(trading))]

    msgs = _debouncer.step(findings, now, recipients_for)
    _save_state(_debouncer.state)
    deliver = deliver or (lambda r, t: _deliver(db, r, t))
    for r, t in msgs:
        try:
            deliver(r, t)
        except Exception as e:
            print(f'[pipeline-alerts] delivery to {r} failed: {type(e).__name__}: {e}')
    if msgs:
        print(f'[pipeline-alerts] {len(msgs)} message(s): ' + '; '.join(f'{r}: {t[:60]}' for r, t in msgs[:6]))
    return msgs
