"""Multi-day (swing) strategy backtest on DAILY bars: one account, a fixed number of position slots,
signals computed after the close and executed at the NEXT day's open, costs charged on every buy and sell.

Works on both data sets:
    India (FYERS daily, rows epoch,o,h,l,c,v):  python tools/backtest_swing.py --data data/history_daily --bench NSE_NIFTY50-INDEX --cost 0.35
    US (Yahoo daily, rows date,o,h,l,c,v):      python tools/backtest_swing.py --data data/us_daily/prices --bench SPY --cost 0.60

Long only (no shorting, no leverage), so it matches delivery trading in India and a cash account abroad.
`--cost` is the ROUND-TRIP cost in percent of traded value (taxes, fees, slippage); half is charged per side.

Honest limits: the stock lists are TODAY's index members, so companies that fell out of the index are
missing (survivorship bias). Read each rule against the "equal-weight buy and hold" line built from the
same list, not against zero.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import statistics
from datetime import datetime, timezone


def load(path: str) -> dict:
    out = {}
    for fn in sorted(os.listdir(path)):
        if not fn.endswith('.csv.gz'):
            continue
        rows = {}
        with gzip.open(os.path.join(path, fn), 'rt') as f:
            for r in csv.reader(f):
                try:
                    d = r[0] if '-' in r[0] else datetime.fromtimestamp(int(r[0]), timezone.utc).date().isoformat()
                    o, h, l, c, v = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                except (ValueError, IndexError):
                    continue
                if c > 0 and o > 0:
                    rows[d] = (o, h, l, c, v)
        if len(rows) >= 260:
            out[fn[:-7]] = rows
    return out


class _Everything:
    def __contains__(self, _):
        return True


_ALL = _Everything()


class Series:
    """One symbol aligned to the market calendar (missing days carry the last close; no trading on them)."""
    def __init__(self, rows: dict, cal: list[str]):
        n = len(cal)
        self.o, self.h, self.l, self.c, self.v, self.live = [None] * n, [None] * n, [None] * n, [None] * n, [0.0] * n, [False] * n
        last = None
        for i, d in enumerate(cal):
            r = rows.get(d)
            if r:
                self.o[i], self.h[i], self.l[i], self.c[i], self.v[i] = r; self.live[i] = True; last = r[3]
            elif last is not None:
                self.o[i] = self.h[i] = self.l[i] = self.c[i] = last
        self.first = next((i for i in range(n) if self.c[i] is not None), n)
        self.member_from = 0          # first calendar index at which this symbol may be BOUGHT
        self._ma, self._cache = {}, {}

    def ma(self, n: int) -> list:
        if n not in self._ma:
            out, s = [None] * len(self.c), 0.0
            for i in range(self.first, len(self.c)):
                s += self.c[i]
                if i - n >= self.first:
                    s -= self.c[i - n]
                if i - self.first + 1 >= n:
                    out[i] = s / n
            self._ma[n] = out
        return self._ma[n]

    def ret(self, i: int, n: int, skip: int = 0):
        a, b = i - skip - n, i - skip
        if a < self.first or self.c[a] in (None, 0):
            return None
        return self.c[b] / self.c[a] - 1

    def hh(self, i: int, n: int):
        return max(self.h[i - n:i]) if i - n >= self.first else None      # highest high of the PRIOR n days

    def ll(self, i: int, n: int):
        return min(self.l[i - n:i]) if i - n >= self.first else None

    def atr(self, i: int, n: int = 14):
        if i - n < self.first + 1:
            return None
        return statistics.mean(max(self.h[k] - self.l[k], abs(self.h[k] - self.c[k - 1]), abs(self.l[k] - self.c[k - 1]))
                               for k in range(i - n + 1, i + 1))

    def rsi(self, i: int, n: int = 2):
        if i - n < self.first:
            return None
        up = dn = 0.0
        for k in range(i - n + 1, i + 1):
            ch = self.c[k] - self.c[k - 1]
            up += max(ch, 0); dn += max(-ch, 0)
        return 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)

    def turnover(self, i: int, n: int = 20):
        if i - n < self.first:
            return 0.0
        return statistics.median(self.c[k] * self.v[k] for k in range(i - n + 1, i + 1))


# ---------------------------------------------------------------------------------------------------------
# Rules. Each returns (exits, entries) decided after the close of day i, executed at the open of day i+1.
#   exits   = set of held symbols to sell
#   entries = ranked list of symbols to buy (best first); the simulator fills free slots in that order
# ---------------------------------------------------------------------------------------------------------
def rule_momentum(i, S, held, P, state):
    """Monthly rotation into the strongest stocks: rank by 6-month return (skipping the last week), only
    stocks above their 200-day average, and only while the market itself is above its 200-day average."""
    if i % P['rebalance'] != 0:
        return set(), []
    if P['regime'] and not state['risk_on'](i):
        return set(held), []
    scored, liquid = [], state['liquid'](i)
    for sym, s in S.items():
        r = s.ret(i, P['lookback'], skip=5)
        ma = s.ma(200)[i]
        if sym not in liquid or r is None or ma is None or not s.live[i] or s.c[i] < ma \
                or s.turnover(i) < P['min_turnover'] or i < s.member_from:
            continue
        scored.append((r, sym))
    top = [sym for _, sym in sorted(scored, reverse=True)[:P['slots']]]
    return {h for h in held if h not in top}, [t for t in top if t not in held]


def rule_breakout(i, S, held, P, state):
    """Trend following: buy a close above the highest high of the prior 55 days; sell on a close below the
    lowest low of the prior 20 days (or 3 ATR below the highest close since entry)."""
    exits = set()
    for sym, pos in held.items():
        s = S[sym]
        pos['peak'] = max(pos.get('peak', s.c[i]), s.c[i])
        lo, a = s.ll(i, P['exit_n']), s.atr(i)
        if (lo is not None and s.c[i] < lo) or (a and s.c[i] < pos['peak'] - P['atr_mult'] * a):
            exits.add(sym)
    if P['regime'] and not state['risk_on'](i):
        return exits, []
    cands, liquid = [], state['liquid'](i)
    for sym, s in S.items():
        if sym in held or sym not in liquid or not s.live[i] or s.turnover(i) < P['min_turnover'] or i < s.member_from:
            continue
        hh = s.hh(i, P['entry_n'])
        if hh is not None and s.c[i] > hh and s.c[i - 1] <= (s.hh(i - 1, P['entry_n']) or 1e18):
            r = s.ret(i, 126) or 0
            cands.append((r, sym))
    return exits, [sym for _, sym in sorted(cands, reverse=True)]


def rule_pullback(i, S, held, P, state):
    """Short-term mean reversion inside an uptrend: a stock above its 200-day average whose 2-day RSI drops
    below 10 is bought; sold on the first close above its 5-day average, or after 10 trading days."""
    exits = set()
    for sym, pos in held.items():
        s = S[sym]
        m5 = s.ma(5)[i]
        if (m5 is not None and s.c[i] > m5) or i - pos['i'] >= P['max_hold']:
            exits.add(sym)
    if P['regime'] and not state['risk_on'](i):
        return exits, []
    cands, liquid = [], state['liquid'](i)
    for sym, s in S.items():
        if sym in held or sym not in liquid or not s.live[i] or s.turnover(i) < P['min_turnover'] or i < s.member_from:
            continue
        ma, r = s.ma(200)[i], s.rsi(i, 2)
        if ma is not None and r is not None and s.c[i] > ma and r < P['rsi_max']:
            cands.append((r, sym))
    return exits, [sym for _, sym in sorted(cands)]


RULES = {
    'momentum rotation (6m, monthly, top 10)': (rule_momentum, dict(rebalance=21, lookback=126, slots=10, regime=True)),
    'momentum rotation, no market filter': (rule_momentum, dict(rebalance=21, lookback=126, slots=10, regime=False)),
    'momentum rotation (12m, monthly, top 10)': (rule_momentum, dict(rebalance=21, lookback=252, slots=10, regime=True)),
    'momentum rotation (6m, monthly, top 20)': (rule_momentum, dict(rebalance=21, lookback=126, slots=20, regime=True)),
    'breakout 55-day high, 20-day low exit': (rule_breakout, dict(entry_n=55, exit_n=20, atr_mult=3.0, slots=10, regime=True)),
    'breakout 20-day high, 10-day low exit': (rule_breakout, dict(entry_n=20, exit_n=10, atr_mult=3.0, slots=10, regime=True)),
    'pullback: RSI(2)<10 in uptrend': (rule_pullback, dict(rsi_max=10, max_hold=10, slots=10, regime=True)),
    'pullback: RSI(2)<5 in uptrend': (rule_pullback, dict(rsi_max=5, max_hold=10, slots=10, regime=True)),
}


def simulate(rule, P, S, cal, bench, capital: float, cost_rt: float, start: int):
    side_cost = cost_rt / 200.0
    cash, held, equity, trades = capital, {}, [], []
    bma = bench.ma(200)
    _liq = {}

    def liquid(i):
        """Point-in-time universe: the N most heavily traded stocks AS OF day i (all of them when N is 0).
        This keeps out small companies that only entered today's index list after they had already risen."""
        n = P.get('top_liquid', 0)
        key = i - i % 5                                  # refresh weekly
        if key not in _liq:
            if not n:
                _liq[key] = _ALL
            else:
                ranked = sorted(((s.turnover(key), sym) for sym, s in S.items() if key >= s.first + 20), reverse=True)
                _liq[key] = {sym for _, sym in ranked[:n]}
        return _liq[key]
    state = {'risk_on': lambda i: bma[i] is not None and bench.c[i] > bma[i], 'liquid': liquid}
    pend_exit, pend_entry = set(), []
    for i in range(start, len(cal)):
        # 1. execute yesterday's decisions at today's open (sells first, to free cash and slots)
        for sym in list(pend_exit):
            s, pos = S[sym], held.get(sym)
            if pos is None or not s.live[i]:
                continue                                  # no bar today (halt): try again tomorrow
            px = s.o[i]
            cash += pos['sh'] * px * (1 - side_cost)
            trades.append((cal[pos['i']], cal[i], sym, px * (1 - side_cost) / (pos['px'] * (1 + side_cost)) - 1, i - pos['i']))
            del held[sym]; pend_exit.discard(sym)
        eq_now = cash + sum(p['sh'] * S[sym].c[i - 1] for sym, p in held.items()) if i else cash
        for sym in pend_entry:
            if len(held) >= P['slots']:
                break
            s = S[sym]
            if sym in held or not s.live[i]:
                continue
            budget = min(cash, eq_now / P['slots'])
            sh = int(budget / (s.o[i] * (1 + side_cost)))
            if sh < 1:
                continue
            cash -= sh * s.o[i] * (1 + side_cost)
            held[sym] = {'sh': sh, 'px': s.o[i], 'i': i}
        # 2. mark to market at the close
        equity.append(cash + sum(p['sh'] * S[sym].c[i] for sym, p in held.items()))
        # 3. decide for tomorrow
        ex, en = rule(i, S, held, P, state)
        pend_exit, pend_entry = set(ex) | pend_exit, en
    return equity, trades


def stats(equity, cal, start, capital):
    days = cal[start:]
    yrs = max(1e-9, (datetime.fromisoformat(days[-1]) - datetime.fromisoformat(days[0])).days / 365.25)
    cagr = (equity[-1] / capital) ** (1 / yrs) - 1
    pk, dd = equity[0], 0.0
    for e in equity:
        pk = max(pk, e); dd = min(dd, e / pk - 1)
    by_year, prev = {}, capital
    for d, e in zip(days, equity):
        by_year[d[:4]] = e
    yr = {}
    for y in sorted(by_year):
        yr[y] = by_year[y] / prev - 1; prev = by_year[y]
    rets = [equity[k] / equity[k - 1] - 1 for k in range(1, len(equity))]
    sharpe = (statistics.mean(rets) / statistics.pstdev(rets) * 252 ** 0.5) if rets and statistics.pstdev(rets) else 0
    return cagr, dd, sharpe, yr


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--data', required=True)
    ap.add_argument('--bench', required=True, help='file stem of the benchmark (index or ETF)')
    ap.add_argument('--cost', type=float, nargs='*', default=[0.35], help='round-trip cost, percent')
    ap.add_argument('--capital', type=float, default=500000)
    ap.add_argument('--min-turnover', type=float, default=0, help='minimum median daily traded value')
    ap.add_argument('--exclude', default='', help='substring: drop symbols whose name contains it (e.g. INDEX)')
    ap.add_argument('--only', default='', help='comma list: restrict the universe to these symbols')
    ap.add_argument('--label', default='')
    ap.add_argument('--top-liquid', type=int, default=0, help='trade only the N most-traded stocks as of each day (0 = all)')
    ap.add_argument('--members-file', default='', help="CSV with Symbol and 'Date added': a stock is only bought from the date it joined the index")
    ap.add_argument('--show-holdings', action='store_true', help='print the most-traded names of the first rule')
    a = ap.parse_args()
    raw = load(a.data)
    bench_rows = raw[a.bench]
    cal = sorted(bench_rows)
    only = {x.strip() for x in a.only.split(',') if x.strip()}
    S = {k: Series(v, cal) for k, v in raw.items()
         if k != a.bench and not (a.exclude and a.exclude in k) and (not only or k in only)}
    bench = Series(bench_rows, cal)
    if a.members_file:
        import bisect
        with open(a.members_file, encoding='utf-8-sig') as f:
            added = {r['Symbol'].strip().replace('.', '-'): (r.get('Date added') or '')[:10] for r in csv.DictReader(f)}
        n_late = 0
        for k, s_ in S.items():
            d = added.get(k, '')
            if d:
                s_.member_from = bisect.bisect_left(cal, d); n_late += d > cal[260]
        print(f'point-in-time membership on: {n_late} of {len(S)} symbols joined the index after the test start')
    start = 260                                            # a year of history before the first decision
    print(f"{a.label or a.data}: {len(S)} symbols | {cal[start]} .. {cal[-1]} ({len(cal) - start} sessions) | capital {a.capital:,.0f}")
    years = sorted({d[:4] for d in cal[start:]})
    hdr = f"{'rule':44} {'cost%':>5} {'CAGR':>7} {'maxDD':>7} {'Sharpe':>6} {'trades':>6} {'win%':>5} {'avg%':>6} {'hold':>5} | " + ' '.join(f'{y:>6}' for y in years)
    print(hdr)

    def row(name, cost, eq, tr):
        cagr, dd, sh, yr = stats(eq, cal, start, a.capital)
        w = 100 * sum(1 for t in tr if t[3] > 0) / len(tr) if tr else 0
        av = 100 * statistics.mean(t[3] for t in tr) if tr else 0
        hd = statistics.mean(t[4] for t in tr) if tr else 0
        print(f"{name:44} {cost:5.2f} {100 * cagr:6.1f}% {100 * dd:6.1f}% {sh:6.2f} {len(tr):6} {w:5.1f} {av:6.2f} {hd:5.0f} | "
              + ' '.join(f'{100 * yr.get(y, 0):6.1f}' for y in years))
    # benchmarks: the index/ETF itself, and equal-weight buy-and-hold of the same (survivor-biased) list
    eq = [a.capital * bench.c[i] / bench.c[start] for i in range(start, len(cal))]
    row(f'BUY & HOLD {a.bench}', 0, eq, [])
    names = [k for k, s in S.items() if s.first <= start]
    eq = [a.capital * statistics.mean(S[k].c[i] / S[k].c[start] for k in names) for i in range(start, len(cal))]
    row(f'BUY & HOLD equal weight ({len(names)} stocks)', 0, eq, [])
    if a.top_liquid:
        base = sorted(((S[k].turnover(start), k) for k in names), reverse=True)[:a.top_liquid]
        eq = [a.capital * statistics.mean(S[k].c[i] / S[k].c[start] for _, k in base) for i in range(start, len(cal))]
        row(f'BUY & HOLD the {a.top_liquid} most-traded at the start', 0, eq, [])
    for name, (fn, P) in RULES.items():
        for cost in a.cost:
            P2 = dict(P, min_turnover=a.min_turnover, top_liquid=a.top_liquid)
            eq, tr = simulate(fn, P2, S, cal, bench, a.capital, cost, start)
            row(name, cost, eq, tr)
            if a.show_holdings and cost == a.cost[0] and name == next(iter(RULES)):
                from collections import Counter
                best = sorted(tr, key=lambda t: -t[3])[:8]
                print('      biggest winners: ' + ', '.join(f'{t[2]} {100 * t[3]:+.0f}% ({t[0][:7]})' for t in best))
                print('      most often held: ' + ', '.join(f'{k} x{v}' for k, v in Counter(t[2] for t in tr).most_common(10)))


if __name__ == '__main__':
    main()
