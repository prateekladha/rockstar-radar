"""Tick-replay backtest (Scanner Architecture v2 — P2). Replays the REAL captured tick log through the
SAME engines the live scanner uses (via radar.replay.replay_stream) and captures the trades the engine
would have taken — exact fidelity, no OHLC approximation.

Why it exists: the OHLC harness (tools/backtest.py) can only sample a few prices per bar, so it misses
the intrabar OB-taps / liquidity sweeps that fire most SMC entries (it generated ~1.5 SMC trades/day
vs ~16/day live). This driver drives the engine tick-by-tick exactly as live did, so the SMC
opportunity (current-price-driven) sees every tap. Entries are read off the live engine state; exits
are checked at the real tick price. Trades come out in the same shape tools/backtest_combined.py's
`allocate` consumes (strat / day / t_entry / at / entry / qty / pnl), so capital contention layers on
unchanged.

P&L is gross (entry→exit × qty), like the other harnesses — trust the SHAPE (entry density, who gets
funded), not the absolute rupee.
"""
from math import floor

from radar.replay import replay_stream


def _exit_hit(pos, px):
    """(exit_price, reason) if the tick price has hit the position's stop or target, else None."""
    if pos['side'] == 'LONG':
        if px <= pos['stop']:
            return pos['stop'], 'stop'
        if pos['target'] and px >= pos['target']:
            return pos['target'], 'target'
    else:
        if px >= pos['stop']:
            return pos['stop'], 'stop'
        if pos['target'] and px <= pos['target']:
            return pos['target'], 'target'
    return None


def _record(trades, pos, exit_px, at, reason):
    direction = 1 if pos['side'] == 'LONG' else -1
    trades.append({
        'symbol': pos['symbol'], 'strat': pos['strat'], 'side': pos['side'], 'day': str(at.date()),
        't_entry': pos['t_entry'], 'at': at, 'entry': pos['entry'], 'qty': pos['qty'],
        'pnl': round((exit_px - pos['entry']) * pos['qty'] * direction, 2), 'reason': reason,
    })


def _capture_hook(engine, smc_engine, cfg, max_risk, trades, positions, counts, last_px):
    """Build the per-tick on_step callback: manage an open position's exit, else look for an entry off
    the live engine state (ORB RETEST_READY ticket, or a tradeable SMC opportunity)."""
    cutoff = str(cfg.get('new_signals_stop', '15:00'))
    max_tps = int(cfg.get('max_trades_per_symbol', 4) or 4)
    min_rr = float(cfg.get('min_net_reward_risk', 2.0) or 0)

    def _open(sym, strat, side, entry, stop, target, at):
        rps = abs(entry - stop)
        qty = int(floor(max_risk / rps)) if rps else 0
        if qty < 1 or side not in ('LONG', 'SHORT'):
            return
        positions[sym] = {'symbol': sym, 'strat': strat, 'side': side, 'entry': entry, 'stop': stop,
                          'target': target, 'qty': qty, 't_entry': at}
        counts[sym] = counts.get(sym, 0) + 1

    def on_step(sym, price, at):
        last_px[sym] = price
        pos = positions.get(sym)
        if pos is not None:                       # manage the open position's exit at the tick price
            hit = _exit_hit(pos, price)
            if hit is not None:
                _record(trades, pos, hit[0], at, hit[1])
                del positions[sym]
            return
        if at.strftime('%H:%M') >= cutoff or counts.get(sym, 0) >= max_tps:
            return
        st = engine.states.get(sym)               # ORB entry: a RETEST_READY carrying a full ticket
        if (st is not None and st.state == 'RETEST_READY' and st.entry and st.stop and st.target
                and (st.net_rr or 0) >= min_rr):
            _open(sym, 'ORB', st.side, st.entry, st.stop, st.target, at)
            return
        se = smc_engine.states.get(sym) if smc_engine is not None else None   # SMC entry: tradeable tap
        opp = getattr(se, 'opportunity', None) if se is not None else None
        pl = getattr(opp, 'trade', None) if opp is not None else None
        if (pl and pl.get('side') in ('LONG', 'SHORT') and pl.get('entry') and pl.get('stop')
                and pl.get('target') and pl.get('confluence', True) and (pl.get('rr') or 0) >= min_rr):
            _open(sym, 'SMC', pl['side'], pl['entry'], pl['stop'], pl['target'], at)

    return on_step


def replay_backtest(engine, smc_engine, root, day: str, interval: int, cfg: dict, max_risk: float,
                    store=None) -> dict:
    """Replay `day`'s ticks through the (already warmed) engines, capturing trades. The engines must be
    pre-warmed (RVOL baselines + ≥101 SMC candles from prior sessions) before calling — replay only
    drives the target day. Pass `store` (radar.tickstore.make_object_store()) to read the tick log from
    the durable OCI archive when it isn't on the local disk — so multi-day backtests run OFF-NODE and
    off the pod, instead of a kubectl-exec pull that truncates big files. Returns {'trades', 'bars',
    'open_at_eod'}."""
    trades, positions, counts, last_px = [], {}, {}, {}
    hook = _capture_hook(engine, smc_engine, cfg, max_risk, trades, positions, counts, last_px)
    out = replay_stream(engine, smc_engine, root, day, interval, on_step=hook, store=store)
    # Square off anything still open at the last seen tick price (intraday is flat by close).
    for sym, pos in list(positions.items()):
        px = last_px.get(sym, pos['entry'])
        _record(trades, pos, px, pos['t_entry'], 'eod')
    return {'trades': trades, 'bars': out.get('bars', 0), 'open_at_eod': len(positions)}
