"""Test simple, rule-based intraday strategy ideas on 5-minute bars, then cost them the same way as ORB/SMC
(tools/backtest_net.py: account sizing, capital limit, charges, slippage, both halves of the data).

Each idea is a small function that looks at ONE symbol-day and returns trade plans. A shared simulator turns
a plan into a trade: enter at the NEXT bar's open after the signal bar closes, exit at the stop (filled at
the stop, or at the open if price gaps through it), at a target, when an exit rule fires on a bar close, or
at the square-off bar. Nothing here uses information from after the signal bar.

    python tools/backtest_ideas.py --history sim_hist.json --capital 196000 --risk-pct 1.5 --slip 5
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

import backtest_net as bn  # noqa: E402

BAR = 5
SQUARE_OFF_IDX = 72          # the 15:15 bar; its close is ~15:20
MIN_STOP_PCT = 0.4           # never size a trade off a stop closer than this (same floor ORB uses)
MIN_STOP_ATR = 0.0           # ...nor closer than this multiple of the stock's daily ATR (set by --min-stop-atr)


def idx_of(hhmm: str) -> int:
    h, m = map(int, hhmm.split(':'))
    return ((h * 60 + m) - (9 * 60 + 15)) // BAR


def load(path: str) -> dict:
    """{symbol: {date_str: [bar dicts in time order]}} keeping only complete sessions (75 bars from 09:15)."""
    raw = json.load(open(path))
    out = {}
    for sym, arr in raw.items():
        by = defaultdict(list)
        for c in arr:
            by[c['at'][:10]].append(c)
        days = {}
        for d, bars in by.items():
            bars.sort(key=lambda c: c['at'])
            if len(bars) >= 73 and bars[0]['at'][11:16] == '09:15':
                days[d] = bars
        if len(days) >= 16:
            out[sym] = dict(sorted(days.items()))
    return out


class Ctx:
    """Everything an idea may know at a point in the day, built only from the past."""
    def __init__(self, sym, day, bars, prev_days, calendar_prev):
        self.sym, self.day, self.bars = sym, day, bars
        prev = prev_days[-1] if prev_days else None
        # "Previous day" facts are only valid when the symbol's last session IS the market's last session.
        self.adjacent = bool(prev) and prev[0]['at'][:10] == calendar_prev
        self.prev_close = prev[-1]['close'] if prev else None
        self.prev_high = max(b['high'] for b in prev) if prev else None
        self.prev_low = min(b['low'] for b in prev) if prev else None
        hist = prev_days[-14:]
        trs = []
        for k, dbars in enumerate(hist):
            hi, lo = max(b['high'] for b in dbars), min(b['low'] for b in dbars)
            pc = hist[k - 1][-1]['close'] if k else dbars[0]['open']
            trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)) / pc * 100)
        self.atr_pct = statistics.mean(trs) if len(trs) >= 10 else None
        # per time-of-day: average cumulative volume and average |move from the open| over the prior sessions
        n = min(len(b) for b in hist) if hist else 0
        self.avg_cum_vol, self.noise = [], []
        if len(hist) >= 10:
            for j in range(n):
                self.avg_cum_vol.append(statistics.mean(sum(b['volume'] for b in dbars[:j + 1]) for dbars in hist))
                self.noise.append(statistics.mean(abs(dbars[j]['close'] / dbars[0]['open'] - 1) for dbars in hist))
        self._vwap = None

    def vwap(self, i):
        if self._vwap is None:
            pv = v = 0.0; self._vwap = []
            for b in self.bars:
                pv += (b['high'] + b['low'] + b['close']) / 3 * b['volume']; v += b['volume']
                self._vwap.append(pv / v if v else b['close'])
        return self._vwap[i]

    def rvol(self, i):
        if i >= len(self.avg_cum_vol) or not self.avg_cum_vol[i]:
            return None
        return sum(b['volume'] for b in self.bars[:i + 1]) / self.avg_cum_vol[i]


def simulate(ctx: Ctx, side: str, sig_i: int, stop: float, target: float | None = None, exit_rule=None,
             last_i: int = SQUARE_OFF_IDX, tag: str = '') -> dict | None:
    """One trade from a plan. exit_rule(i) -> True closes the trade at bar i's close."""
    bars = ctx.bars
    ei = sig_i + 1
    if ei >= min(last_i, len(bars) - 1):
        return None
    entry = bars[ei]['open']
    d = 1 if side == 'LONG' else -1
    floor = entry * max(MIN_STOP_PCT, MIN_STOP_ATR * (ctx.atr_pct or 0)) / 100
    if (entry - stop) * d < floor:
        stop = entry - d * floor
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    qty = int(bn.BASE_RISK / risk)
    if qty < 1:
        return None
    exit_px = reason = None
    xi = ei
    for i in range(ei, min(last_i, len(bars) - 1) + 1):
        b = bars[i]; xi = i
        if (b['low'] <= stop) if d == 1 else (b['high'] >= stop):
            exit_px = min(stop, b['open']) if d == 1 else max(stop, b['open']); reason = 'stop'; break
        if target is not None and ((b['high'] >= target) if d == 1 else (b['low'] <= target)):
            exit_px = target; reason = 'target'; break
        if i >= last_i or i == len(bars) - 1:
            exit_px = b['close']; reason = 'square_off'; break
        if exit_rule is not None and i > ei and exit_rule(i):
            exit_px = b['close']; reason = 'rule'; break
    pnl = (exit_px - entry) * qty * d
    return {'symbol': ctx.sym, 'side': side, 'day': ctx.day, 't_entry': bars[ei]['at'][:19], 'at': bars[xi]['at'][:19],
            'entry': entry, 'qty': qty, 'pnl': pnl, 'result_r': pnl / bn.BASE_RISK, 'reason': reason, 'tag': tag}


# ---------------------------------------------------------------------------------------------------------
# Ideas. Each returns a list of trades for one symbol-day (usually 0 or 1).
# ---------------------------------------------------------------------------------------------------------
def gap(ctx: Ctx, mode='go', min_atr=0.5, rvol_min=0.0):
    """Opening gap of at least min_atr x daily ATR. 'go' trades WITH the gap when the first bar closes in its
    direction; 'fade' trades AGAINST it when the first bar closes against it (target = yesterday's close).
    Stop beyond the first bar's far side."""
    if not (ctx.adjacent and ctx.atr_pct):
        return []
    b0 = ctx.bars[0]
    g = (b0['open'] / ctx.prev_close - 1) * 100
    if abs(g) < min_atr * ctx.atr_pct:
        return []
    if rvol_min and (ctx.rvol(0) or 0) < rvol_min:
        return []
    up_bar = b0['close'] > b0['open']
    if mode == 'go':
        if g > 0 and up_bar:
            return [simulate(ctx, 'LONG', 0, b0['low'], tag='gap_go')]
        if g < 0 and not up_bar:
            return [simulate(ctx, 'SHORT', 0, b0['high'], tag='gap_go')]
    else:
        if g > 0 and not up_bar:
            return [simulate(ctx, 'SHORT', 0, b0['high'], target=ctx.prev_close, tag='gap_fade')]
        if g < 0 and up_bar:
            return [simulate(ctx, 'LONG', 0, b0['low'], target=ctx.prev_close, tag='gap_fade')]
    return []


def vwap_trend(ctx: Ctx, start='09:30', until='11:30', rvol_min=1.5, max_trades=1):
    """Price closes across VWAP with above-normal volume: trade in that direction, exit when a bar closes
    back across VWAP, else at the close."""
    out, n = [], 0
    s, u = idx_of(start), idx_of(until)
    i = s
    while i < u and n < max_trades:
        b, pb = ctx.bars[i], ctx.bars[i - 1]
        v, pv = ctx.vwap(i), ctx.vwap(i - 1)
        side = 'LONG' if (pb['close'] <= pv and b['close'] > v) else 'SHORT' if (pb['close'] >= pv and b['close'] < v) else None
        if side and (not rvol_min or (ctx.rvol(i) or 0) >= rvol_min):
            d = 1 if side == 'LONG' else -1
            t = simulate(ctx, side, i, v - d * 0.003 * v, exit_rule=lambda k, d=d: (ctx.bars[k]['close'] - ctx.vwap(k)) * d < 0,
                         tag='vwap_trend')
            if t:
                out.append(t); n += 1
                i = max(i, next((k for k, bb in enumerate(ctx.bars) if bb['at'][:19] == t['at']), i))
        i += 1
    return out


def noise_band(ctx: Ctx, mult=1.0, check_every=6, until='14:00', rvol_min=0.0):
    """Intraday momentum on a 'noise' boundary (Zarattini, Aziz & Barbon style): the band around the open is
    the average move-from-open seen at that time of day over the prior 14 sessions. A half-hourly close
    OUTSIDE the band is taken as abnormal demand: trade with it, trail at the band/VWAP, exit at the close."""
    if not (ctx.noise and ctx.adjacent):
        return []
    o = ctx.bars[0]['open']
    hi_ref, lo_ref = max(o, ctx.prev_close), min(o, ctx.prev_close)
    for i in range(check_every - 1, idx_of(until), check_every):
        if i >= len(ctx.noise):
            break
        up, dn = hi_ref * (1 + mult * ctx.noise[i]), lo_ref * (1 - mult * ctx.noise[i])
        c = ctx.bars[i]['close']
        side = 'LONG' if c > up else 'SHORT' if c < dn else None
        if not side or (rvol_min and (ctx.rvol(i) or 0) < rvol_min):
            continue
        d = 1 if side == 'LONG' else -1

        def out_rule(k, d=d):
            if k >= len(ctx.noise):
                return False
            trail = max(hi_ref * (1 + mult * ctx.noise[k]), ctx.vwap(k)) if d == 1 else \
                min(lo_ref * (1 - mult * ctx.noise[k]), ctx.vwap(k))
            return (ctx.bars[k]['close'] - trail) * d < 0
        stop = min(up, ctx.vwap(i)) if d == 1 else max(dn, ctx.vwap(i))
        t = simulate(ctx, side, i, stop, exit_rule=out_rule, tag='noise_band')
        return [t] if t else []
    return []


def prior_day_break(ctx: Ctx, until='11:30', rvol_min=1.5):
    """First 5-minute close beyond yesterday's high (long) or low (short) with above-normal volume. Stop at the
    far side of the breakout bar; hold to the close."""
    if not ctx.adjacent:
        return []
    for i in range(1, idx_of(until)):
        b, pb = ctx.bars[i], ctx.bars[i - 1]
        if pb['close'] <= ctx.prev_high < b['close']:
            side, stop = 'LONG', min(b['low'], ctx.prev_high * 0.999)
        elif pb['close'] >= ctx.prev_low > b['close']:
            side, stop = 'SHORT', max(b['high'], ctx.prev_low * 1.001)
        else:
            continue
        if rvol_min and (ctx.rvol(i) or 0) < rvol_min:
            return []
        t = simulate(ctx, side, i, stop, tag='pd_break')
        return [t] if t else []
    return []


def vwap_revert(ctx: Ctx, start='10:00', until='14:00', k=2.5, min_pct=1.0):
    """Fade a stretch from VWAP: when price is at least k standard deviations (of today's close-minus-VWAP so
    far) AND min_pct% away from VWAP, trade back toward it. Target VWAP; stop the same distance again."""
    devs = []
    for i in range(0, idx_of(until)):
        v = ctx.vwap(i); dev = ctx.bars[i]['close'] - v
        if i >= idx_of(start) and len(devs) >= 6:
            sd = statistics.pstdev(devs)
            if sd > 0 and abs(dev) >= k * sd and abs(dev) / v * 100 >= min_pct:
                side = 'SHORT' if dev > 0 else 'LONG'
                c = ctx.bars[i]['close']
                t = simulate(ctx, side, i, c + dev, target=v, tag='vwap_revert')
                return [t] if t else []
        devs.append(dev)
    return []


def late_momentum(ctx: Ctx, first='09:45', enter='14:55', market_sign=None):
    """Market-intraday-momentum idea (Gao, Han, Li & Zhou): the direction of the first half hour (from
    yesterday's close) predicts the last half hour. Enter ~15:00 in that direction, exit at the square-off."""
    if not ctx.adjacent:
        return []
    r = ctx.bars[idx_of(first) - 1]['close'] / ctx.prev_close - 1
    sign = market_sign if market_sign is not None else (1 if r > 0 else -1 if r < 0 else 0)
    if not sign:
        return []
    i = idx_of(enter)
    c = ctx.bars[i]['close']
    t = simulate(ctx, 'LONG' if sign > 0 else 'SHORT', i, c * (1 - sign * 0.0075), tag='late_mom')
    return [t] if t else []


IDEAS = {
    'gap and go (>=0.5 ATR)': lambda c, m: gap(c, 'go', 0.5),
    'gap and go (>=1 ATR)': lambda c, m: gap(c, 'go', 1.0),
    'gap fade (>=0.5 ATR)': lambda c, m: gap(c, 'fade', 0.5),
    'gap fade (>=1 ATR)': lambda c, m: gap(c, 'fade', 1.0),
    'VWAP cross trend, RVOL>=1.5': lambda c, m: vwap_trend(c),
    'VWAP cross trend, no RVOL': lambda c, m: vwap_trend(c, rvol_min=0),
    'noise-band momentum': lambda c, m: noise_band(c),
    'noise-band momentum, RVOL>=1.5': lambda c, m: noise_band(c, rvol_min=1.5),
    'noise-band momentum, 1.5x band': lambda c, m: noise_band(c, mult=1.5),
    'prior-day high/low break, RVOL>=1.5': lambda c, m: prior_day_break(c),
    'prior-day high/low break, no RVOL': lambda c, m: prior_day_break(c, rvol_min=0),
    'VWAP stretch fade (2.5 sd, 1%)': lambda c, m: vwap_revert(c),
    'VWAP stretch fade (3 sd, 1.5%)': lambda c, m: vwap_revert(c, k=3.0, min_pct=1.5),
    'last-half-hour momentum (own first 30m)': lambda c, m: late_momentum(c),
    'last-half-hour momentum (market first 30m)': lambda c, m: late_momentum(c, market_sign=m),
}


def run(H: dict, names=None) -> dict:
    calendar = sorted({d for days in H.values() for d in days})
    prev_of = {d: (calendar[i - 1] if i else None) for i, d in enumerate(calendar)}
    # market direction of the first half hour: the average of all symbols' first-30-minute return that day
    first = defaultdict(list)
    built = {}
    for sym, days in H.items():
        dl = list(days.items())
        for k, (d, bars) in enumerate(dl):
            ctx = Ctx(sym, d, bars, [b for _, b in dl[max(0, k - 14):k]], prev_of[d])
            built[(sym, d)] = ctx
            if ctx.adjacent:
                first[d].append(bars[idx_of('09:45') - 1]['close'] / ctx.prev_close - 1)
    msign = {d: (1 if statistics.mean(v) > 0 else -1) for d, v in first.items() if v}
    out = {}
    for name, fn in IDEAS.items():
        if names and name not in names:
            continue
        trades = []
        for (sym, d), ctx in built.items():
            if ctx.atr_pct is None:           # needs a history window; also keeps every idea on the same days
                continue
            trades += [t for t in fn(ctx, msign.get(d)) if t]
        out[name] = trades
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--history', required=True)
    ap.add_argument('--capital', type=float, default=196000)
    ap.add_argument('--risk-pct', type=float, default=1.5)
    ap.add_argument('--slip', type=float, default=5.0)
    ap.add_argument('--max-positions', type=int, default=12)
    ap.add_argument('--until', default='14:30')
    ap.add_argument('--min-stop-atr', type=float, default=0.0, help='widen every stop to at least this x daily ATR')
    ap.add_argument('--only', default='', help='substring filter on idea names')
    ap.add_argument('--dump', help='write the gross trade lists here as JSON')
    a = ap.parse_args()
    global MIN_STOP_ATR
    MIN_STOP_ATR = a.min_stop_atr
    cfg = json.load(open(ROOT / 'config.json'))
    H = load(a.history)
    res = run(H, [n for n in IDEAS if a.only.lower() in n.lower()])
    days = sorted({t['day'] for tr in res.values() for t in tr})
    half = days[len(days) // 2]
    print(f"{len(H)} symbols | {len(days)} sessions {days[0]}..{days[-1]} | capital {a.capital:,.0f} | risk {a.risk_pct}% | "
          f"slippage {a.slip:g} bps/side | max {a.max_positions} positions | min stop {a.min_stop_atr:g} x ATR")
    print(f"{'idea':44} {'gross n':>7} {'grossR':>7} | {'ALL net':>9} {'n':>4} {'win%':>5} {'R/tr':>6} {'maxDD':>8} | {'1st half':>9} {'R/tr':>6} | {'2nd half':>9} {'R/tr':>6}")
    for name, tr in res.items():
        cells = []
        for keep in (lambda d: True, lambda d: d < half, lambda d: d >= half):
            until = None if 'last-half-hour' in name else a.until
            rows = bn.apply_reality([t for t in tr if keep(t['day'])], cfg, capital=a.capital, risk_pct=a.risk_pct,
                                    slippage_bps=a.slip, max_positions=a.max_positions, entry_until=until)
            cells.append(bn.summarize(rows, a.capital))
        al, h1, h2 = cells
        gross_r = statistics.mean(t['result_r'] for t in tr) if tr else 0
        print(f"{name:44} {len(tr):7} {gross_r:7.3f} | {al['net']:9,.0f} {al['trades']:4} {al['win_pct']:5.1f} {al['mean_r']:6.3f} "
              f"{al['max_dd']:8,.0f} | {h1['net']:9,.0f} {h1['mean_r']:6.3f} | {h2['net']:9,.0f} {h2['mean_r']:6.3f}")
    if a.dump:
        json.dump(res, open(a.dump, 'w'))


if __name__ == '__main__':
    main()
