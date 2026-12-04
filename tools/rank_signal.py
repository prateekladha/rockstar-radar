"""Does any candidate signal PREDICT per-trade outcome? Prerequisite for 'best-first ranking': under a
tight capital budget, funding by rank only helps if the rank correlates with result-R. We bucket every
ORB + SMC trade's result_r by each available feature (R:R, RVOL, OR-width, SMC score/conf) and print the
mean result_r per bucket. A feature whose buckets climb monotonically is a usable rank key; a flat one is
noise (don't rank on it). Usage: python tools/rank_signal.py <history.json>
"""
import os
import sys
from statistics import fmean

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))

import backtest as smcbt            # noqa: E402
import backtest_orb as obt          # noqa: E402
from radar.utils import load_config  # noqa: E402


def _buckets(trades, feat, edges, getter):
    """Mean result_r per [edge_i, edge_{i+1}) bucket of `feat`, with counts."""
    rows = [(getter(t), t.get('result_r')) for t in trades]
    rows = [(x, r) for x, r in rows if x is not None and r is not None]
    print(f'  {feat:10s} (n={len(rows)}):')
    for lo, hi in zip(edges, edges[1:]):
        grp = [r for x, r in rows if lo <= x < hi]
        if grp:
            print(f'    [{lo:>5}, {hi:>5}) : n {len(grp):4d}  mean result_r {fmean(grp):+0.3f}')


def main():
    path = sys.argv[1]
    cfg = load_config()
    mr = float(cfg['capital_inr']) * float(cfg['risk_pct']) / 100.0
    hist = smcbt.load_history(path)

    orb = obt.run_orb(hist, cfg, mr, min_rr=2.0)
    smc = smcbt.run(hist, cfg, min_score=50, max_risk=mr, target_mode='nearest', min_rr=2.0)
    print(f'ORB trades {len(orb)} | SMC trades {len(smc)}\n')

    print('ORB — does the candidate feature predict result_r?')
    _buckets(orb, 'R:R', [2.0, 2.5, 3.0, 4.0, 6.0, 100], lambda t: (t.get('sig') or t).get('rr'))
    _buckets(orb, 'RVOL', [0, 1.25, 1.5, 2.0, 3.0, 100], lambda t: (t.get('sig') or t).get('rvol'))
    _buckets(orb, 'OR-width%', [0, 0.3, 0.6, 1.0, 1.5, 10], lambda t: (t.get('sig') or t).get('or_width'))

    print('\nSMC — does the candidate feature predict result_r?')
    _buckets(smc, 'score', [0, 40, 50, 60, 70, 101], lambda t: t.get('score'))
    _buckets(smc, 'conf', [0, 0.2, 0.4, 0.6, 0.8, 1.01], lambda t: t.get('conf'))


if __name__ == '__main__':
    main()
