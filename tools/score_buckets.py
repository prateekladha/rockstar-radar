#!/usr/bin/env python3
"""Backtest the CURRENT strategy on a history file, then validate the SMC score by bucket.

Runs tools/backtest.py's replay (faithful detectors + Level Engine, per config.json) over the history,
then aggregates realised R / win-rate / PnL by entry-score bucket. A score that has edge shows win_rate
and avg_r RISING across buckets; if 70-79 ≈ 90-100, the ≥80 gate isn't buying anything (→ rescale /
rebalance the score, decisions C/D in docs/SMC_FIDELITY.md).

Usage:  python tools/score_buckets.py history.json [--min-score 35] [--capital 600000] [--risk 1.0]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # for `import backtest`

import backtest as bt                                        # noqa: E402
from radar.smc_engine import score_bucket_report             # noqa: E402
from radar.utils import load_config                          # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('history')
    ap.add_argument('--min-score', type=int, default=35, help='gate used for the backtest (keep LOW to '
                    'populate every bucket, then read where the edge actually appears)')
    ap.add_argument('--capital', type=float, default=None)
    ap.add_argument('--risk', type=float, default=None)
    args = ap.parse_args()

    cfg = load_config()
    capital = args.capital if args.capital is not None else float(cfg.get('capital_inr', 600000))
    risk = args.risk if args.risk is not None else float(cfg.get('risk_pct', 1.0))
    max_risk = capital * risk / 100.0

    history = bt.load_history(args.history)
    if not history:
        print('No usable history (need > warmup candles per symbol).', file=sys.stderr)
        sys.exit(1)
    trades = bt.run(history, cfg, min_score=args.min_score, max_risk=max_risk, use_exit_engine=True)

    print(f'\nSymbols: {len(history)}   Trades: {len(trades)}   '
          f"(faithful_detectors={cfg.get('smc_faithful_detectors')}, level_engine={cfg.get('use_level_engine')})")
    print(f'{"bucket":>8} {"n":>5} {"win_rate":>9} {"avg_r":>7} {"total_pnl":>12}')
    print('-' * 45)
    for b in score_bucket_report(trades):
        wr = f"{b['win_rate']:.0%}" if b['win_rate'] is not None else '—'
        ar = f"{b['avg_r']:+.2f}" if b['avg_r'] is not None else '—'
        print(f"{b['bucket']:>8} {b['n']:>5} {wr:>9} {ar:>7} {b['total_pnl']:>12,.0f}")
    print('\nRead: win_rate & avg_r should RISE down the buckets. Flat → the score is not discriminating.')


if __name__ == '__main__':
    main()
