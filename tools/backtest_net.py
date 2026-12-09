"""Turn a raw backtest trade list into what an account of a given size would actually have made.

The strategy harnesses (backtest.py, backtest_orb.py) report GROSS results: every signal is taken, at the
exact signal price, with no charges and unlimited capital. That overstates results badly. This module is the
single place that applies the three things a real account has:

  1. sizing from the account  - risk_pct of capital per trade, capped by the per-position notional limit;
  2. a capital limit          - a trade is skipped when the margin it needs (notional / leverage) is not free,
                                or when max_positions are already open;
  3. costs                    - brokerage + statutory charges (server/charges.py, the same model paper trading
                                uses) and adverse slippage on both the entry and the exit.

Usage:
    python tools/backtest_net.py --history sim_hist.json --capital 196000
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

from server import charges  # noqa: E402

BASE_RISK = 6000.0   # the fixed rupee risk the gross harnesses size every trade with


def _dt(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def apply_reality(trades: list[dict], cfg: dict, *, capital: float, risk_pct: float = 1.0,
                  slippage_bps: float = 3.0, leverage: float = 5.0, max_positions: int = 0,
                  entry_from: str | None = None, entry_until: str | None = None,
                  base_risk: float = BASE_RISK) -> list[dict]:
    """Replay gross trades in entry-time order against one account. Returns the trades actually taken, each
    with `net` (rupees after charges and slippage), `costs`, `qty` and `r_net` (net / rupees risked)."""
    rates = charges.rates_from_config(cfg)
    notional_cap = float(cfg.get('max_position_notional_mult', 0) or 0) * capital
    risk_rupees = capital * risk_pct / 100.0
    rows = sorted(trades, key=lambda t: _dt(t['t_entry']))
    open_: list[tuple[datetime, float]] = []          # (exit time, margin held)
    out = []
    for t in rows:
        t0, t1 = _dt(t['t_entry']), _dt(t['at'])
        hhmm = t0.strftime('%H:%M')
        if (entry_from and hhmm < entry_from) or (entry_until and hhmm >= entry_until):
            continue
        open_ = [o for o in open_ if o[0] > t0]
        if max_positions and len(open_) >= max_positions:
            continue
        d = 1 if t['side'] == 'LONG' else -1
        entry = float(t['entry'])
        exit_ = entry + t['pnl'] / (t['qty'] * d)      # the harness's exit price, recovered from its P&L
        qty = int(t['qty'] * risk_rupees / base_risk)
        if notional_cap > 0:
            qty = min(qty, int(notional_cap / entry))
        free = capital - sum(o[1] for o in open_)
        qty = min(qty, int(free * leverage / entry))   # what the free margin can carry
        if qty < 1:
            continue
        open_.append((t1, qty * entry / leverage))
        gross = (exit_ - entry) * qty * d
        cost = charges.trade_charges(t['side'], entry, exit_, qty, rates).get('total', 0.0)
        slip = (entry + exit_) * qty * slippage_bps / 1e4
        risked = base_risk * qty / t['qty']            # the harness sizes every trade to risk base_risk
        out.append({**t, 'qty': qty, 'gross': gross, 'costs': cost + slip, 'net': gross - cost - slip,
                    'r_net': ((gross - cost - slip) / risked) if risked else None})
    return out


def summarize(rows: list[dict], capital: float) -> dict:
    byd = defaultdict(float)
    for r in rows:
        byd[r['day']] += r['net']
    days = [byd[d] for d in sorted(byd)]
    eq = pk = dd = 0.0
    for v in days:
        eq += v; pk = max(pk, eq); dd = min(dd, eq - pk)
    rs = [r['r_net'] for r in rows if r.get('r_net') is not None]
    wins = [r['net'] for r in rows if r['net'] > 0]
    return {'trades': len(rows), 'days': len(days), 'net': sum(days), 'pct': 100 * sum(days) / capital if capital else 0,
            'green': sum(v > 0 for v in days), 'median_day': statistics.median(days) if days else 0,
            'worst_day': min(days) if days else 0, 'max_dd': dd, 'costs': sum(r['costs'] for r in rows),
            'gross': sum(r['gross'] for r in rows), 'win_pct': 100 * len(wins) / len(rows) if rows else 0,
            'mean_r': statistics.mean(rs) if rs else 0}


HEAD = f"{'variant':34} {'trades':>6} {'gross':>9} {'costs':>8} {'net':>9} {'%cap':>6} {'win%':>5} {'R/trade':>7} {'green':>7} {'worst day':>9} {'max DD':>8}"


def line(label: str, s: dict) -> str:
    return (f"{label:34} {s['trades']:6} {s['gross']:9,.0f} {s['costs']:8,.0f} {s['net']:9,.0f} {s['pct']:5.1f}% "
            f"{s['win_pct']:5.1f} {s['mean_r']:7.3f} {s['green']:3}/{s['days']:<3} {s['worst_day']:9,.0f} {s['max_dd']:8,.0f}")


def compare(a, cfg, bt, obt) -> None:
    """Baseline vs named rule changes, each replayed and then costed identically. One row per variant and
    period, so a change has to hold up in BOTH halves of the data, not just overall."""
    hist = bt.load_history(a.history)
    variants = [] if a.no_baseline else [('baseline', {})]
    for v in a.variant:
        m = re.match(r'^(.*?):\s*(\w+=.*)$', v)      # the name itself may contain ':' ("R:R gate")
        name, kv = (m.group(1), m.group(2)) if m else (v, '')
        over = {}
        for item in filter(None, kv.split(',')):
            k, _, raw = item.partition('=')
            try:
                over[k.strip()] = json.loads(raw)
            except json.JSONDecodeError:
                over[k.strip()] = raw
        variants.append((name, over))
    bps = a.slip[0]
    print(f"{a.strategy.upper()} | capital {a.capital:,.0f} | risk {a.risk_pct}% | slippage {bps:g} bps/side | entries {a.entry_from or 'open'}-{a.until} | "
          f"max {a.max_positions} positions")
    rows_out = []
    for name, over in variants:
        c = dict(cfg); kw = {}
        for k, v in over.items():
            if k == 'min_rr':
                kw['min_rr'] = float(v)
            elif k in ('hold_to_close', 'ema_filter', 'midday_skip', 'regime', 'structure_exit', 'use_exit_engine'):
                kw[k] = bool(v)
            elif k in ('adx_min', 'daily_adx_min', 'conf_min'):
                kw[k] = float(v)
            elif k in ('target_mode', 'stop_mode', 'entry_mode', 'dynamic_target'):
                kw[k] = str(v)
            elif k == 'rvol_confirm':
                c['rvol_thresholds'] = {mode: {**th, 'confirm': float(v)}
                                        for mode, th in (c.get('rvol_thresholds') or {}).items()}
            else:
                c[k] = v
        kw.setdefault('min_rr', 2.0)
        if a.strategy == 'smc':
            tr = bt.run(hist, c, 0, BASE_RISK, **kw)
        else:
            kw.setdefault('adx_min', 0)
            tr = obt.run_orb(hist, c, BASE_RISK, **kw)
        tr = [{**t, 'day': str(t['day'])} for t in tr]
        days = sorted({t['day'] for t in tr}) or ['']
        half = days[len(days) // 2]
        cells = []
        for keep in (lambda d: True, lambda d: d < half, lambda d: d >= half):
            r = apply_reality([t for t in tr if keep(t['day'])], c, capital=a.capital, risk_pct=a.risk_pct,
                              slippage_bps=bps, max_positions=a.max_positions, entry_until=a.until,
                              entry_from=a.entry_from)
            cells.append(summarize(r, a.capital))
        rows_out.append((name, len(tr), cells))
        unknown = [k for k in over if k not in cfg and k not in ('min_rr', 'hold_to_close', 'ema_filter', 'midday_skip', 'rvol_confirm',
                                                            'regime', 'structure_exit', 'use_exit_engine', 'adx_min',
                                                            'daily_adx_min', 'conf_min', 'target_mode', 'stop_mode',
                                                            'entry_mode', 'dynamic_target')]
        if unknown:
            print(f'  WARNING {name}: {unknown} are not config.json keys (hidden constant or typo)', flush=True)
        print(f'  replayed {name}: {len(tr)} gross trades', flush=True)
    print(f"\n{'variant':30} {'gross n':>7} | {'ALL net':>9} {'n':>4} {'R/tr':>6} {'maxDD':>8} | {'1st half':>9} {'R/tr':>6} | {'2nd half':>9} {'R/tr':>6}")
    for name, n, (al, h1, h2) in rows_out:
        print(f"{name:30} {n:7} | {al['net']:9,.0f} {al['trades']:4} {al['mean_r']:6.3f} {al['max_dd']:8,.0f} | "
              f"{h1['net']:9,.0f} {h1['mean_r']:6.3f} | {h2['net']:9,.0f} {h2['mean_r']:6.3f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--history', required=True, help='bars JSON in tools/backtest.py load_history format')
    ap.add_argument('--capital', type=float, default=196000)
    ap.add_argument('--risk-pct', type=float, default=1.0)
    ap.add_argument('--slip', type=float, nargs='*', default=[3.0, 5.0], help='slippage in bps per side')
    ap.add_argument('--max-positions', type=int, default=12)
    ap.add_argument('--variant', action='append', default=[], metavar='NAME:key=value,key=value',
                    help='compare a rule change against the baseline, e.g. "wide stop:orb_min_stop_pct=0.6". '
                         'Repeatable. Values are JSON (true, 2.5, "structure"). min_rr=<n> sets the R:R gate.')
    ap.add_argument('--no-baseline', action='store_true', help='skip the baseline replay (already known)')
    ap.add_argument('--strategy', choices=('orb', 'smc'), default='orb')
    ap.add_argument('--from', dest='entry_from', default=None, help='earliest entry time in --variant comparisons')
    ap.add_argument('--until', default='11:30', help='entry cutoff used in --variant comparisons')
    ap.add_argument('--trades-cache', help='read/write the gross trade lists here (the replay is the slow part)')
    a = ap.parse_args()

    import backtest as bt
    import backtest_orb as obt
    cfg = json.load(open(ROOT / 'config.json'))
    cfg['use_level_engine'] = True
    if a.variant:
        return compare(a, cfg, bt, obt)
    cache = Path(a.trades_cache) if a.trades_cache else None
    if cache and cache.exists():
        gross = json.load(open(cache))
    else:
        hist = bt.load_history(a.history)
        gross = {}
        for name, kw in (('target', {}), ('hold', {'hold_to_close': True})):
            tr = obt.run_orb(hist, dict(cfg), BASE_RISK, min_rr=2.0, adx_min=0, **kw)
            gross[name] = [{k: (str(v) if isinstance(v, datetime) else v) for k, v in t.items()} for t in tr]
            print(f'replayed ORB exit={name}: {len(tr)} gross trades', flush=True)
        if cache:
            json.dump(gross, open(cache, 'w'))

    all_days = sorted({t['day'] for t in gross['target']})
    half = all_days[len(all_days) // 2]
    spans = (('all days', lambda d: True), (f'first half (<{half})', lambda d: d < half),
             (f'second half (>={half})', lambda d: d >= half))
    print(f"capital {a.capital:,.0f} | risk {a.risk_pct}%/trade | max {a.max_positions} positions | "
          f"{len(all_days)} sessions {all_days[0]}..{all_days[-1]}")
    for bps in a.slip:
        for span, keep in spans:
            print(f'\n== slippage {bps:g} bps per side | {span}')
            print(HEAD)
            for exit_name in ('target', 'hold'):
                for until in (None, '11:30', '10:15', '09:45'):
                    tr = [t for t in gross[exit_name] if keep(t['day'])]
                    rows = apply_reality(tr, cfg, capital=a.capital, risk_pct=a.risk_pct, slippage_bps=bps,
                                         max_positions=a.max_positions, entry_until=until)
                    label = f"exit={'plan target' if exit_name == 'target' else 'stop or close'}, entries<{until or 'any'}"
                    print(line(label, summarize(rows, a.capital)))


if __name__ == '__main__':
    main()
