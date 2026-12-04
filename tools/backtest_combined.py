"""Combined ORB+SMC SHARED-CAPITAL backtest — validates the ORB-priority capital reservation.

The per-strategy harnesses (backtest_orb, backtest) each assume UNLIMITED capital: every signal that
clears the gates becomes a trade. Reality is the opposite — ORB and SMC share ONE margin budget, and SMC
is tradeable from ~09:15 while ORB retests only fire ~09:30+, so greedy early SMC fills can STARVE the
later ORB retests. This simulates that: all ORB + SMC entry events across every symbol are merged into one
time-ordered stream and funded against a shared margin budget, positions freeing their margin at their
exit. We run it with the reservation OFF vs ON and compare ORB fill-rate + total P&L.

Margins are approximate (notional / leverage); trust the SHAPE (who gets starved, the fill-rate delta),
not the absolute ₹. Usage: python tools/backtest_combined.py <history.json> [--leverage 5] [--frac 0.5]
"""
import bisect
import heapq
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))

import backtest as smcbt            # noqa: E402
import backtest_orb as obt          # noqa: E402
from radar.utils import load_config  # noqa: E402
from server.order_engine import _reserve_amount, _hhmm_min  # noqa: E402 (reuse the LIVE reservation math)


def _minutes(dt):
    return dt.hour * 60 + dt.minute


def _candidates(trades, strat, leverage):
    """Turn harness trade records into fundable events. margin ≈ notional / leverage (the gate funds on
    margin, capped by capital). pnl is the harness's outcome at the risk-sized qty."""
    out = []
    for t in trades:
        te, tx, entry, qty = t.get('t_entry'), t.get('at'), t.get('entry'), t.get('qty')
        if te is None or tx is None or not entry or not qty:
            continue
        rvol = (t.get('sig') or {}).get('rvol')   # conviction, for RVOL-first ranking (None -> 0)
        out.append({'strat': strat, 'day': str(t.get('day')), 't_entry': te, 't_exit': tx,
                    'pnl': float(t.get('pnl') or 0.0), 'margin': (qty * entry) / leverage,
                    'rvol': float(rvol) if rvol is not None else 0.0})
    return out


RANK_BUCKET_MIN = 15   # candidates within the same 15-min bucket compete; rank them by conviction


def allocate(cands, capital, reserve_frac, open_min, until_min, rank='fcfs'):
    """Walk the merged ORB+SMC event stream against a shared margin budget. ORB gets the full remaining
    budget; SMC gets it minus the decaying ORB reservation (0 when no ORB demand that day remains).
    Positions free their margin at t_exit. `rank`: 'fcfs' funds in strict entry-time order (first-come);
    'rvol' funds HIGHEST-RVOL first within each 15-min bucket (temporal order preserved across buckets, so
    a slot only opens once an earlier position frees). Returns funded/total counts + P&L per strategy."""
    orb_times = {}
    for c in cands:
        if c['strat'] == 'ORB':
            orb_times.setdefault(c['day'], []).append(_minutes(c['t_entry']))
    for d in orb_times:
        orb_times[d].sort()

    def orb_demand(day, nowmin):   # any ORB entry still to come today (>= now) => demand present
        times = orb_times.get(day, [])
        return bisect.bisect_left(times, nowmin) < len(times)

    if rank == 'rvol':   # time-bucketed, highest conviction first within each bucket
        order = sorted(cands, key=lambda c: (c['day'], _minutes(c['t_entry']) // RANK_BUCKET_MIN,
                                             -c['rvol'], c['t_entry']))
    else:                # first-come, first-served (strict entry time)
        order = sorted(cands, key=lambda c: c['t_entry'])

    committed, frees = 0.0, []      # frees: min-heap of (t_exit, margin)
    funded = {'ORB': 0, 'SMC': 0}
    total = {'ORB': 0, 'SMC': 0}
    fpnl = {'ORB': 0.0, 'SMC': 0.0}
    for ev in order:
        total[ev['strat']] += 1
        while frees and frees[0][0] <= ev['t_entry']:
            committed -= heapq.heappop(frees)[1]
        avail = capital - committed
        if ev['strat'] == 'SMC':
            nm = _minutes(ev['t_entry'])
            avail -= _reserve_amount(capital, reserve_frac, open_min, until_min, nm,
                                     orb_demand(ev['day'], nm))
        if 0 < ev['margin'] <= avail:
            committed += ev['margin']
            heapq.heappush(frees, (ev['t_exit'], ev['margin']))
            funded[ev['strat']] += 1
            fpnl[ev['strat']] += ev['pnl']
    return funded, total, fpnl


def main():
    path = sys.argv[1]

    def opt(n, d):
        return float(sys.argv[sys.argv.index(n) + 1]) if n in sys.argv else d
    leverage = opt('--leverage', 5.0)
    frac = opt('--frac', None)
    cfg = load_config()
    capital = float(cfg['capital_inr'])
    mr = capital * float(cfg['risk_pct']) / 100.0
    if frac is None:
        frac = float(cfg.get('orb_reserve_frac', 0.5) or 0.5)
    open_min = _hhmm_min(cfg.get('open_range_start', '09:15'), 555)
    until_min = _hhmm_min(cfg.get('orb_reserve_until', '11:00'), 660)

    hist = smcbt.load_history(path)
    print(f'symbols {len(hist)} | capital ₹{capital:.0f} | leverage {leverage:g}x | '
          f'reserve {frac:.0%} decaying {cfg.get("open_range_start")}→{cfg.get("orb_reserve_until")}\n')

    orb = _candidates(obt.run_orb(hist, cfg, mr, min_rr=2.0), 'ORB', leverage)
    smc = _candidates(smcbt.run(hist, cfg, min_score=50, max_risk=mr, target_mode='nearest', min_rr=2.0),
                      'SMC', leverage)
    cands = orb + smc

    for label, rf, rk in [('reserve OFF, first-come', 0.0, 'fcfs'),
                          (f'reserve ON ({frac:.0%}), first-come', frac, 'fcfs'),
                          (f'reserve ON ({frac:.0%}), RVOL-first', frac, 'rvol')]:
        f, t, fp = allocate(cands, capital, rf, open_min, until_min, rank=rk)
        orb_rate = (f['ORB'] / t['ORB'] * 100) if t['ORB'] else 0
        smc_rate = (f['SMC'] / t['SMC'] * 100) if t['SMC'] else 0
        print(f'{label:>28} | ORB {f["ORB"]:3d}/{t["ORB"]:3d} ({orb_rate:3.0f}%)  '
              f'SMC {f["SMC"]:3d}/{t["SMC"]:3d} ({smc_rate:3.0f}%)  '
              f'P&L ORB {fp["ORB"]:+10.0f}  SMC {fp["SMC"]:+8.0f}  total {fp["ORB"]+fp["SMC"]:+11.0f}')


if __name__ == '__main__':
    main()
