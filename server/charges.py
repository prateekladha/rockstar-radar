"""Statutory + brokerage cost model for INTRADAY EQUITY on NSE (FYERS schedule).

Pure, side-effect-free. Given the buy-leg and sell-leg values of a round-trip intraday trade,
return the itemised costs a real FYERS order would incur, so paper P&L can be booked NET of costs
(the single biggest reason a paper "winner" is a live loser).

Every rate is sourced from FYERS's published charges (verified 2026-11-23 — see
docs/PAPER_LIVE_PARITY.md) and is overridable via config so it can be trued-up against a real
contract note. Nothing here is estimated beyond what FYERS publishes.

Intraday equity specifics baked in:
  - Brokerage: min(cap, pct% of each leg's turnover), charged PER executed order (both legs).
  - STT: sell side only.
  - Stamp duty: buy side only.
  - Exchange txn + SEBI + IPFT: both sides (on total turnover).
  - GST: on (brokerage + exchange txn + clearing (0) + SEBI fee + IPFT) — not on STT or stamp (fyers.in/charges-list).
"""
from __future__ import annotations

# FYERS INTRADAY EQUITY (NSE) rate card — defaults; override via config (see _rates()).
DEFAULT_RATES = {
    'brokerage_pct': 0.03,     # % of each leg's turnover
    'brokerage_cap': 20.0,     # ₹ cap per executed order (leg)
    'stt_sell_pct': 0.025,     # % on the SELL leg only
    'exch_txn_pct': 0.0030699, # % NSE equity, both legs (fyers.in/charges-list, read 2026-12-19)
    'sebi_per_cr': 10.0,       # ₹ per crore of turnover, both legs
    'ipft_per_cr': 0.01,       # ₹ per crore NSE IPFT, both legs (fyers.in/charges-list: ₹0.01/Crore)
    'stamp_buy_pct': 0.003,    # % on the BUY leg only
    'gst_pct': 18.0,           # % on (brokerage + exch_txn + clearing + SEBI fee + ipft)
}

_PER_CR = 1e7  # ₹ per crore -> fraction: amount * rate_per_cr / 1e7


def _rates(cfg: dict | None) -> dict:
    """Merge config overrides over the published defaults. Accepts a flat cfg dict whose keys match
    DEFAULT_RATES (missing/None keys keep the default)."""
    r = dict(DEFAULT_RATES)
    if cfg:
        for k in r:
            v = cfg.get(k)
            if v is not None:
                try:
                    r[k] = float(v)
                except (TypeError, ValueError):
                    pass
    return r


def rates_from_config(cfg: dict | None) -> dict:
    """Map a full app config (its ``cost_*`` keys) to the rate dict the cost functions expect.

    Lets operators true-up rates against a real contract note via config without touching code. Any
    missing/None ``cost_*`` key falls back to the published default."""
    if not cfg:
        return dict(DEFAULT_RATES)
    mapping = {
        'brokerage_pct': 'cost_brokerage_pct', 'brokerage_cap': 'cost_brokerage_cap',
        'stt_sell_pct': 'cost_stt_sell_pct', 'exch_txn_pct': 'cost_exch_txn_pct',
        'sebi_per_cr': 'cost_sebi_per_cr', 'ipft_per_cr': 'cost_ipft_per_cr',
        'stamp_buy_pct': 'cost_stamp_buy_pct', 'gst_pct': 'cost_gst_pct',
    }
    return _rates({rate_key: cfg.get(cfg_key) for rate_key, cfg_key in mapping.items()})


_CFG_RATES = {'at': 0.0, 'rates': None}


def config_rates(max_age: float = 60.0) -> dict:
    """The charge rates of the app's config.json (`cost_*` keys), re-read at most once a minute - for callers
    that price many rows in one request (Order.public) and must not open the file per row."""
    import time
    now = time.monotonic()
    if _CFG_RATES['rates'] is None or now - _CFG_RATES['at'] > max_age:
        try:
            from radar.utils import load_config
            _CFG_RATES['rates'] = rates_from_config(load_config())
        except Exception:
            _CFG_RATES['rates'] = dict(DEFAULT_RATES)
        _CFG_RATES['at'] = now
    return _CFG_RATES['rates']


def _leg_brokerage(turnover: float, r: dict) -> float:
    return min(r['brokerage_cap'], r['brokerage_pct'] / 100.0 * turnover) if turnover > 0 else 0.0


def round_trip_charges(buy_value: float, sell_value: float, cfg: dict | None = None) -> dict:
    """Itemised intraday round-trip costs for a trade with the given buy-leg and sell-leg values (₹).

    Returns a dict: brokerage, stt, exch_txn, sebi, ipft, stamp, gst, total (all ₹, rounded 2dp).
    buy_value/sell_value are price*qty of each leg (order of legs doesn't matter for cost)."""
    r = _rates(cfg)
    buy_value = max(0.0, float(buy_value or 0.0))
    sell_value = max(0.0, float(sell_value or 0.0))
    turnover = buy_value + sell_value

    brokerage = _leg_brokerage(buy_value, r) + _leg_brokerage(sell_value, r)
    stt = r['stt_sell_pct'] / 100.0 * sell_value
    exch_txn = r['exch_txn_pct'] / 100.0 * turnover
    sebi = r['sebi_per_cr'] / _PER_CR * turnover
    ipft = r['ipft_per_cr'] / _PER_CR * turnover
    stamp = r['stamp_buy_pct'] / 100.0 * buy_value
    gst = r['gst_pct'] / 100.0 * (brokerage + exch_txn + sebi + ipft)
    total = brokerage + stt + exch_txn + sebi + ipft + stamp + gst
    return {
        'brokerage': round(brokerage, 2), 'stt': round(stt, 2), 'exch_txn': round(exch_txn, 2),
        'sebi': round(sebi, 2), 'ipft': round(ipft, 2), 'stamp': round(stamp, 2),
        'gst': round(gst, 2), 'total': round(total, 2),
    }


def trade_charges(side: str, entry_fill: float, exit_fill: float, qty: int,
                  cfg: dict | None = None) -> dict:
    """Round-trip costs for one intraday position, mapping entry/exit fills to buy/sell legs by side.

    LONG  -> buy at entry, sell at exit.   SHORT -> sell at entry, buy at exit.
    Returns the same dict as round_trip_charges (zeros if qty/prices missing)."""
    try:
        q = int(qty or 0)
    except (TypeError, ValueError):
        q = 0
    if q <= 0 or not entry_fill or not exit_fill:
        return round_trip_charges(0.0, 0.0, cfg)
    entry_val, exit_val = float(entry_fill) * q, float(exit_fill) * q
    if side == 'LONG':
        buy_value, sell_value = entry_val, exit_val
    else:  # SHORT: entry is the sell leg
        buy_value, sell_value = exit_val, entry_val
    return round_trip_charges(buy_value, sell_value, cfg)


def row_charges(o, exit_fill: float, cfg: dict | None = None) -> dict:
    """Round-trip ESTIMATE for a position row from what it actually traded: the entry leg is qty x fill price; the exit
    leg is the parts booked earlier (manual part-closes, part-filled legs - their value follows from booked_qty and
    booked_pnl against the fill price) plus the rest at `exit_fill`. Not counted: the extra flat brokerage of each
    additional exit order (the row does not keep how many there were) - the estimate is value-based.
    APPROXIMATE after shares added in FYERS were merged into a row that had already part-closed: the row's fill price
    then becomes FYERS's average over all buys, so both the entry value and the booked parts' value are re-based on it
    (the row is already noted 'FYERS average after part closes - approximate')."""
    try:
        q = int(o.qty or 0)
        basis = float(o.fill_price if o.fill_price is not None else o.entry)
        bq = max(0, min(q, int(getattr(o, 'booked_qty', 0) or 0)))
        bpnl = float(getattr(o, 'booked_pnl', 0.0) or 0.0)
    except (TypeError, ValueError):
        return round_trip_charges(0.0, 0.0, cfg)
    if q <= 0 or not basis or not exit_fill:
        return round_trip_charges(0.0, 0.0, cfg)
    d = 1 if o.side == 'LONG' else -1
    entry_val = basis * q
    exit_val = (basis * bq + bpnl * d) + float(exit_fill) * (q - bq)
    return round_trip_charges(entry_val, exit_val, cfg) if o.side == 'LONG' else round_trip_charges(exit_val, entry_val, cfg)


# FYERS EQUITY DELIVERY (CNC) rate card, for the swing strategy's live fills (server/swing_orders.py). Source:
# https://fyers.in/charges-list/ (read 2026-12-19): brokerage ₹20 or 0.3 % per executed order (lower); STT 0.1 % on
# BUY and SELL; NSE exchange transaction 0.0030699 %; SEBI ₹10 / crore; NSE IPFT ₹0.01 / crore; stamp 0.015 % on the buy; GST 18 % on
# brokerage + exchange + SEBI + IPFT; DP charge ₹12.5 + GST per scrip on the SELL (debit) side. An ESTIMATE until it is
# trued up against a contract note (the DP charge is per scrip per day; it is booked per sell order here).
DELIVERY_RATES = {
    'brokerage_pct': 0.3, 'brokerage_cap': 20.0, 'stt_pct': 0.1, 'exch_txn_pct': 0.0030699,
    'sebi_per_cr': 10.0, 'ipft_per_cr': 0.01, 'stamp_buy_pct': 0.015, 'gst_pct': 18.0, 'dp_sell': 12.5,
}


def delivery_leg_charges(side: str, value: float, rates: dict | None = None) -> dict:
    """Itemised charges of ONE delivery (CNC) order leg of `value` (₹ = fill price x qty), side 'BUY' or 'SELL'."""
    r = {**DELIVERY_RATES, **{k: float(v) for k, v in (rates or {}).items() if k in DELIVERY_RATES and v is not None}}
    v = max(0.0, float(value or 0.0))
    if v <= 0:
        return {k: 0.0 for k in ('brokerage', 'stt', 'exch_txn', 'sebi', 'ipft', 'stamp', 'dp', 'gst', 'total')}
    sell = str(side).upper() == 'SELL'
    brokerage = min(r['brokerage_cap'], r['brokerage_pct'] / 100.0 * v)
    stt = r['stt_pct'] / 100.0 * v
    exch = r['exch_txn_pct'] / 100.0 * v
    sebi = r['sebi_per_cr'] / _PER_CR * v
    ipft = r['ipft_per_cr'] / _PER_CR * v
    stamp = 0.0 if sell else r['stamp_buy_pct'] / 100.0 * v
    dp = r['dp_sell'] * (1 + r['gst_pct'] / 100.0) if sell else 0.0
    gst = r['gst_pct'] / 100.0 * (brokerage + exch + sebi + ipft)
    total = brokerage + stt + exch + sebi + ipft + stamp + dp + gst
    return {'brokerage': round(brokerage, 2), 'stt': round(stt, 2), 'exch_txn': round(exch, 2), 'sebi': round(sebi, 2),
            'ipft': round(ipft, 2), 'stamp': round(stamp, 2), 'dp': round(dp, 2), 'gst': round(gst, 2),
            'total': round(total, 2)}
