"""Pull a long history of intraday bars from FYERS for many symbols, one gzip CSV per symbol.

Built for strategy research: the 56-session sample we had cannot tell an edge from a lucky stretch. This
pulls up to a year of 5-minute bars (all FYERS keeps) for a whole universe (e.g. the Nifty 500), so strategies and the
"how many stocks should we scan" question can be tested on enough data.

  * Read-only market data. Uses the FYERS history API in 100-day windows (the limit for intraday bars).
  * Paced well under the FYERS limits and aborts on repeated rate-limit replies, because more than a few
    per-minute breaches in a day gets the app blocked for the day.
  * Resumable: a symbol whose file is complete is skipped, so a dropped run just continues.
  * The access token is read where the tool runs and is never printed or written.

In the pod (token from the database):
    python tools/fetch_history.py --symbols-file data/nifty500.csv --out /tmp/hist
Locally (token from the environment: FYERS_APP_ID, FYERS_ACCESS_TOKEN):
    python tools/fetch_history.py --symbols "NSE:SBIN-EQ,NSE:TCS-EQ" --days 365 --out ./hist
Output rows: epoch,open,high,low,close,volume  (epoch = bar start, UTC seconds)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

WINDOW_DAYS = 100            # FYERS: at most 100 days per request for intraday resolutions
MAX_DAILY_DEPTH_DAYS = 1820  # daily bars go back about five years
MAX_DEPTH_DAYS = 364         # FYERS serves intraday bars for about the last year only; a request that STARTS
                             # earlier is rejected whole ("Invalid input"), even if most of it is in range
IST = timezone(timedelta(hours=5, minutes=30))


def creds(user_id: int):
    """(app_id, access_token) from the environment, else from the app database (inside the pod)."""
    app_id, token = os.environ.get('FYERS_APP_ID'), os.environ.get('FYERS_ACCESS_TOKEN')
    if app_id and token:
        return app_id, token
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent) if '__file__' in globals() else '/app')
    from server import scanners
    from server.crypto import decrypt
    from server.db import SessionLocal
    from server.models import User
    db = SessionLocal()
    try:
        own = scanners._own_broker(db, db.get(User, user_id))
        if own is None or not own.token_enc or not scanners._token_is_fresh_today(own):
            raise SystemExit('No valid FYERS login for today: log in first.')
        return own.app_id, decrypt(own.token_enc)
    finally:
        db.close()


def symbols_from(args) -> list[str]:
    out = []
    if args.symbols:
        out += [s.strip() for s in args.symbols.split(',') if s.strip()]
    if args.symbols_file:
        with open(args.symbols_file, encoding='utf-8-sig') as f:
            rows = list(csv.reader(f))
        head = [h.strip().lower() for h in rows[0]]
        col = head.index('symbol') if 'symbol' in head else 0
        out += [r[col].strip() for r in rows[1 if 'symbol' in head else 0:] if len(r) > col and r[col].strip()]
    seen, clean = set(), []
    for s in out:
        s = s if s.startswith('NSE:') else f'NSE:{s}-EQ'
        if s not in seen:
            seen.add(s); clean.append(s)
    return clean


class Pacer:
    """At most `rate` requests a second and `per_min` a minute."""
    def __init__(self, rate: float, per_min: int):
        self.gap, self.per_min, self.stamps = 1.0 / rate, per_min, []

    def wait(self):
        now = time.monotonic()
        self.stamps = [t for t in self.stamps if now - t < 60]
        if len(self.stamps) >= self.per_min:
            time.sleep(60 - (now - self.stamps[0]) + 0.05)
        if self.stamps:
            time.sleep(max(0.0, self.gap - (time.monotonic() - self.stamps[-1])))
        self.stamps.append(time.monotonic())


class RateLimited(Exception):
    pass


class FetchFailed(Exception):
    """The request failed for a reason other than 'there is no data' - the symbol must be retried, not saved."""


def fetch(fy, pacer: Pacer, symbol: str, resolution: str, frm: datetime, to: datetime) -> list:
    data = {'symbol': symbol, 'resolution': resolution, 'date_format': '0',
            'range_from': str(int(frm.timestamp())), 'range_to': str(int(to.timestamp())), 'cont_flag': '1'}
    for attempt in range(3):
        pacer.wait()
        try:
            resp = fy.history(data=data)
        except Exception as e:
            resp = {'s': 'error', 'message': f'{type(e).__name__}: {e}'}
        if isinstance(resp, dict) and resp.get('s') == 'ok':
            return resp.get('candles') or []
        msg = str((resp or {}).get('message', '')).lower() if isinstance(resp, dict) else str(resp).lower()
        code = (resp or {}).get('code') if isinstance(resp, dict) else None
        if code in (-429, 429, -360) or 'limit' in msg or 'too many' in msg:
            if attempt == 2:
                raise RateLimited(msg[:80])
            time.sleep(65)                       # sit out the whole minute window before trying again
            continue
        # Genuinely nothing there: no data, unknown symbol, or a range older than FYERS keeps ("Invalid input").
        if 'no data' in msg or 'invalid input' in msg or code in (-300, -50) or (isinstance(resp, dict) and resp.get('s') == 'no_data'):
            return []
        if attempt == 2:
            raise FetchFailed(f'{symbol}: {msg[:90]}')
        time.sleep(2)
    return []


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--symbols', default='')
    ap.add_argument('--symbols-file', default='')
    ap.add_argument('--days', type=int, default=MAX_DEPTH_DAYS, help='calendar days of history (FYERS keeps ~1 year)')
    ap.add_argument('--end-days-ago', type=int, default=0, help='end the range this many days back (to add an older slice)')
    ap.add_argument('--resolution', default='5', help="FYERS resolution: minutes (1, 5, 15...) or 'D' for daily")
    ap.add_argument('--out', default='./hist')
    ap.add_argument('--rate', type=float, default=2.0, help='requests per second (FYERS allows 10)')
    ap.add_argument('--per-min', type=int, default=110, help='requests per minute (FYERS allows 200)')
    ap.add_argument('--user-id', type=int, default=1)
    a = ap.parse_args()
    syms = symbols_from(a)
    if not syms:
        raise SystemExit('no symbols given')
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    app_id, token = creds(a.user_id)
    from fyers_apiv3 import fyersModel
    fy = fyersModel.FyersModel(client_id=app_id, token=token, is_async=False, log_path=tempfile.gettempdir())
    pacer = Pacer(a.rate, a.per_min)
    daily = a.resolution.upper() in ('D', '1D')
    # FYERS keeps ~1 year of intraday bars and ~5 years of daily bars; daily requests may span 365 days.
    depth, window = (MAX_DAILY_DEPTH_DAYS, 365) if daily else (MAX_DEPTH_DAYS, WINDOW_DAYS)
    today = datetime.now(IST).replace(hour=23, minute=59, second=0, microsecond=0)
    end = today - timedelta(days=a.end_days_ago)
    start = max(end - timedelta(days=a.days), today - timedelta(days=depth))
    windows, t = [], end
    while t > start:
        f = max(start, t - timedelta(days=window - 1))
        windows.append((f, t)); t = f - timedelta(seconds=1)
    todo = [s for s in syms if not (out / f'{s.replace(":", "_")}.csv.gz').exists()]
    print(f'{len(syms)} symbols ({len(syms) - len(todo)} already done) | {a.days} days in {len(windows)} windows | '
          f'~{len(todo) * len(windows)} requests | est {len(todo) * len(windows) / min(a.rate * 60, a.per_min):.0f} min', flush=True)
    t0, done, rows_total, empty, limited, failed = time.time(), 0, 0, [], 0, []
    for s in todo:
        bars = {}
        try:
            for f, t in windows:
                got = fetch(fy, pacer, s, a.resolution, f, t)
                for c in got:
                    bars[int(c[0])] = c
                if not got and bars:
                    break                        # nothing older (listed later than this window): stop early
            limited = 0
        except FetchFailed as e:
            failed.append(str(e))      # network / server error: leave no file so the next run retries it
            continue
        except RateLimited as e:
            limited += 1
            print(f'  RATE LIMITED on {s}: {e}', flush=True)
            if limited >= 2:
                raise SystemExit('Stopping: FYERS is rate-limiting. Re-run later; finished symbols are kept.')
            time.sleep(120)
            continue
        if not bars:
            empty.append(s)
        tmp = out / f'{s.replace(":", "_")}.csv.gz.part'
        with gzip.open(tmp, 'wt', newline='') as fh:
            w = csv.writer(fh)
            for ts in sorted(bars):
                w.writerow(bars[ts][:6])
        tmp.rename(out / f'{s.replace(":", "_")}.csv.gz')     # atomic: a file with this name is complete
        done += 1; rows_total += len(bars)
        if done % 25 == 0 or done + len(failed) == len(todo):
            el = time.time() - t0
            print(f'  {done}/{len(todo)} symbols | {rows_total:,} bars | {el / 60:.1f} min elapsed, '
                  f'~{el / done * (len(todo) - done) / 60:.0f} min left', flush=True)
    print(f'DONE: {done} symbols written, {rows_total:,} bars, {len(empty)} with no data {empty[:8]}', flush=True)
    if failed:
        print(f'NOT SAVED (errors, re-run to retry): {len(failed)} {failed[:6]}', flush=True)


if __name__ == '__main__':
    main()
