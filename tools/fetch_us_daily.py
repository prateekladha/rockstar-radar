"""Download daily prices for US stocks/ETFs from Yahoo Finance's public chart endpoint, one gzip CSV per
symbol, for strategy research. Read-only public market data; no account or key involved.

    python tools/fetch_us_daily.py --symbols-file data/us_daily/lists/sp500.csv --extra SPY,QQQ,IWM --out data/us_daily/prices

Output rows: date,open,high,low,close,volume  with open/high/low/close ADJUSTED for splits and dividends
(each scaled by adjclose/close), so returns computed from them are total returns.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

URL = 'https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d&events=div%2Csplit'


def fetch(sym: str, rng: str) -> list[tuple]:
    req = urllib.request.Request(URL.format(sym=urllib.parse.quote(sym), rng=rng),
                                 headers={'User-Agent': 'Mozilla/5.0 (research-client)'})
    with urllib.request.urlopen(req, timeout=30) as r:
        res = json.loads(r.read().decode('utf-8'))['chart']['result'][0]
    ts = res.get('timestamp') or []
    q = res['indicators']['quote'][0]
    adj = (res['indicators'].get('adjclose') or [{}])[0].get('adjclose') or q['close']
    rows = []
    for i, t in enumerate(ts):
        o, h, l, c, v, a = q['open'][i], q['high'][i], q['low'][i], q['close'][i], q['volume'][i], adj[i]
        if None in (o, h, l, c, a) or not c:
            continue
        k = a / c
        rows.append((datetime.fromtimestamp(t, timezone.utc).date().isoformat(),
                     round(o * k, 4), round(h * k, 4), round(l * k, 4), round(a, 4), int(v or 0)))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--symbols-file', default='')
    ap.add_argument('--extra', default='', help='comma-separated extra tickers (ETFs)')
    ap.add_argument('--range', default='10y')
    ap.add_argument('--out', default='data/us_daily/prices')
    ap.add_argument('--gap', type=float, default=0.6, help='seconds between requests')
    a = ap.parse_args()
    syms = [s.strip() for s in a.extra.split(',') if s.strip()]
    if a.symbols_file:
        with open(a.symbols_file, encoding='utf-8-sig') as f:
            rows = list(csv.DictReader(f))
        syms += [r['Symbol'].strip().replace('.', '-') for r in rows if r.get('Symbol')]   # BRK.B -> BRK-B
    syms = list(dict.fromkeys(syms))
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    todo = [s for s in syms if not (out / f'{s}.csv.gz').exists()]
    print(f'{len(syms)} symbols, {len(todo)} to fetch', flush=True)
    failed, t0 = [], time.time()
    for n, s in enumerate(todo, 1):
        for attempt in range(3):
            try:
                rows = fetch(s, a.range)
                break
            except Exception as e:
                rows = None
                wait = 20 if '429' in str(e) else 3
                if attempt == 2:
                    failed.append((s, str(e)[:60]))
                time.sleep(wait)
        if rows:
            tmp = out / f'{s}.csv.gz.part'
            with gzip.open(tmp, 'wt', newline='') as fh:
                csv.writer(fh).writerows(rows)
            tmp.rename(out / f'{s}.csv.gz')
        if n % 50 == 0 or n == len(todo):
            print(f'  {n}/{len(todo)} | {time.time() - t0:.0f}s | failed {len(failed)}', flush=True)
        time.sleep(a.gap)
    print('DONE. failed:', failed[:10])


if __name__ == '__main__':
    main()
