#!/usr/bin/env python3
"""Fetch intraday history from FYERS into the backtest's history.json format.

Needs a live FYERS session: FYERS_APP_ID + FYERS_ACCESS_TOKEN in the environment / local .env
(run `python launch.py login` first). Output JSON shape (consumed by tools/backtest.py):

    {"NSE:RELIANCE-EQ": [{"at": "<iso>", "open":.., "high":.., "low":.., "close":.., "volume":..}, ...], ...}

Usage:
    python tools/fetch_history.py --days 30 --out history.json                 # built-in liquid list
    python tools/fetch_history.py --days 30 --symbols NSE:TCS-EQ,NSE:SBIN-EQ --out history.json
    python tools/fetch_history.py --days 30 --universe universe.csv --limit 40 --out history.json

FYERS serves intraday history in windows, so each symbol is fetched in chunks and merged; the adapter
rate-limits every request. 5-minute history typically reaches back a few months.
"""
import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.fyers import FyersAdapter                 # noqa: E402
from radar.selecting import load_universe            # noqa: E402
from radar.utils import IST, load_config, now_ist, read_env    # noqa: E402

read_env()   # load FYERS_APP_ID / FYERS_ACCESS_TOKEN from the local .env (same as launch.py)

# ~30 liquid NSE names so the tool runs with no extra files; override with --symbols / --universe.
DEFAULT_SYMBOLS = [f'NSE:{s}-EQ' for s in (
    'RELIANCE', 'TCS', 'HDFCBANK', 'ICICIBANK', 'INFY', 'SBIN', 'AXISBANK', 'KOTAKBANK', 'LT',
    'BHARTIARTL', 'ITC', 'HINDUNILVR', 'BAJFINANCE', 'MARUTI', 'SUNPHARMA', 'TATAMOTORS',
    'TATASTEEL', 'JSWSTEEL', 'HINDALCO', 'ADANIPORTS', 'POWERGRID', 'NTPC', 'COALINDIA', 'ONGC',
    'TITAN', 'ULTRACEMCO', 'WIPRO', 'HCLTECH', 'TECHM', 'DRREDDY')]


def fetch_symbol(adapter, symbol, resolution, start, end, chunk_days=30):
    merged = {}
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=chunk_days), end)
        try:
            for c in adapter.history(symbol, resolution, int(cur.timestamp()), int(nxt.timestamp())):
                merged[int(c.at.timestamp())] = c
        except Exception as e:
            print(f'  ! {symbol} {cur.date()}..{nxt.date()}: {type(e).__name__}: {e}', file=sys.stderr)
        cur = nxt
    return [merged[k] for k in sorted(merged)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--days', type=int, default=30, help='calendar days of history to fetch')
    ap.add_argument('--resolution', default='5', help="FYERS resolution ('5' = 5-min, '1', 'D', ...)")
    ap.add_argument('--symbols', default='', help='comma-separated NSE:SYM-EQ list')
    ap.add_argument('--universe', default='', help='universe CSV (symbol,industry) to pull symbols from')
    ap.add_argument('--limit', type=int, default=0, help='cap the number of symbols')
    ap.add_argument('--out', default='history.json')
    args = ap.parse_args()

    try:
        adapter = FyersAdapter(load_config())
    except Exception as e:
        print(f'FYERS not ready: {e}\nRun `python launch.py login` first, then retry.', file=sys.stderr)
        sys.exit(1)

    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(',') if s.strip()]
    elif args.universe:
        symbols = [s for s, _ in load_universe(Path(args.universe))]
    else:
        symbols = DEFAULT_SYMBOLS
    if args.limit:
        symbols = symbols[:args.limit]

    end = now_ist()
    start = end - timedelta(days=args.days)
    data, total = {}, 0
    for i, sym in enumerate(symbols, 1):
        candles = fetch_symbol(adapter, sym, args.resolution, start, end)
        data[sym] = [{'at': c.at.isoformat(), 'open': c.open, 'high': c.high,
                      'low': c.low, 'close': c.close, 'volume': c.volume} for c in candles]
        total += len(candles)
        print(f'[{i}/{len(symbols)}] {sym}: {len(candles)} candles')

    Path(args.out).write_text(json.dumps(data))
    print(f'\nWrote {args.out}: {len(data)} symbols, {total} candles '
          f'({start.date()} → {end.date()}, {args.resolution}-res).')
    print(f'Next:  python tools/score_buckets.py {args.out} --min-score 80')


if __name__ == '__main__':
    main()
