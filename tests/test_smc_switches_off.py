"""The owner-gated SMC switches ship OFF, and OFF is the previous behaviour exactly.

`smc_incremental_structure` (incremental swing/internal structure, equal-level retirement, latest-break score /
note, candle-clock zone recency) and `smc_luxalgo_ob_freshness` (fresh order block = LuxAlgo rule only) change
which SMC setups exist, so they stay OFF until the owner signs them off. With both OFF, everything the engine
decides - per tick: the opportunity (score, zone, levels, blocks, latest break, note, trade plan); per candle:
trend, pivots, structures, order blocks, equal levels, ATR - must hash to the digests produced by the code
BEFORE these changes (base commit, measured with this same fingerprint). The new data-only fields (the plan's
`stop_source` and rule D's `ob_touches` / `vwap_pct`, the opportunity's swing/internal/aligned breaks) are not part of the fingerprint.
"""
import hashlib
import json
import random
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radar.models import Candle, Instrument, Tick
from radar.smc_engine import SMCEngine

IST = timezone(timedelta(hours=5, minutes=30))

def walk(n, seed, start=datetime(2026, 1, 5, 9, 15, tzinfo=IST), px=1000.0, vol=0.004):
    rng, out, day, k = random.Random(seed), [], start, 0
    while len(out) < n:
        at = day + timedelta(minutes=5 * k)
        o = px
        c = max(1.0, o * (1 + rng.gauss(0, vol)))
        h, l = max(o, c) * (1 + abs(rng.gauss(0, vol / 2))), min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
        out.append(Candle(at=at, open=round(o, 2), high=round(h, 2), low=round(l, 2), close=round(c, 2),
                          volume=1000 + rng.randrange(5000)))
        px = c; k += 1
        if k == 75:
            k, day = 0, day + timedelta(days=1)
    return out

def ob(b): return (b.time.isoformat(), b.bias, b.high, b.low, b.body_high, b.body_low, b.mitigated)
def brk(s): return None if s is None else (s.structure_type, s.bias, s.level, s.time.isoformat(), bool(s.internal))
def piv(p): return None if p is None else (p.level, p.time.isoformat(), p.is_strong)

def state_fp(st):
    return (st.trend, piv(st.swing_high), piv(st.swing_low), piv(st.internal_high), piv(st.internal_low),
            [brk(s) for s in st.structures], [ob(b) for b in st.order_blocks], list(st.equal_highs),
            list(st.equal_lows), st.atr)

def opp_fp(o):
    if o is None: return None
    tr = {k: v for k, v in (o.trade or {}).items() if k not in ('stop_source', 'ob_touches', 'vwap_pct')} if o.trade is not None else None
    return (o.score, o.zone.zone_type if o.zone else None, o.price, o.strong_high, o.strong_low, o.weak_high,
            o.weak_low, [ob(b) for b in o.bullish_order_blocks], [ob(b) for b in o.bearish_order_blocks],
            brk(o.recent_structure), o.note, json.dumps(tr, sort_keys=True, default=str))

def run(cfg, seed, n_seed=300, n=700, vol=0.004):
    cs = walk(n, seed, vol=vol)
    e = SMCEngine([Instrument('X', daily_atr_pct=2.0)], dict(cfg))
    e.load_historical_candles('X', cs[:n_seed])
    h = hashlib.sha256()
    st = e.states['X']
    for c in cs[n_seed:]:
        path = [c.open, c.low, c.high, c.close] if c.close >= c.open else [c.open, c.high, c.low, c.close]
        for px in path:
            e.process_tick('X', Tick('X', px, c.at))
            h.update(repr(opp_fp(st.opportunity)).encode())
        e.process_candle('X', c)
        h.update(repr(state_fp(st)).encode())
    return h.hexdigest()


# (config, walk seed, walk volatility) -> sha256 produced by the BASE commit's radar/smc_engine.py
BASE_DIGESTS = [
    ({'smc_faithful_detectors': True}, 1, 0.004,
     '69985b883a44cd71bb0ad37a85dee322c605866144ef67a0de4da82aa6702089'),
    ({'smc_faithful_detectors': True}, 2, 0.0015,
     'bac7b2f704782571fc6a010b2ac3c25dae0450c2187a2a9ac64497aaa0a61e00'),
    ({'smc_faithful_detectors': True, 'smc_stop_beyond_liquidity': True, 'smc_atr_stop_floor': True}, 3, 0.004,
     '39446146015d132b6657b0c370dcd467829492197266da9ec1fe5a65c7a71f57'),
    ({'smc_faithful_detectors': False}, 4, 0.004,
     '128e3c023127075d023e5144d8ad4a8c74dc994c97a250274be343ebb9cbc655'),
]
OFF = {'smc_incremental_structure': False, 'smc_luxalgo_ob_freshness': False}
ON = {'smc_incremental_structure': True, 'smc_luxalgo_ob_freshness': True}


class SwitchesOffIsTheBaseBehaviour(unittest.TestCase):
    def test_keys_absent_equals_base(self):
        for cfg, seed, vol, want in BASE_DIGESTS:
            self.assertEqual(run(cfg, seed, vol=vol), want, cfg)

    def test_keys_false_equals_base(self):
        for cfg, seed, vol, want in BASE_DIGESTS:
            self.assertEqual(run(dict(cfg, **OFF), seed, vol=vol), want, cfg)

    def test_each_switch_alone_and_both_change_the_engine(self):
        # the fingerprint is sensitive: switching either change on is visible in it
        cfg, seed, vol, base = BASE_DIGESTS[0]
        for over in ({'smc_incremental_structure': True}, {'smc_luxalgo_ob_freshness': True}, ON):
            self.assertNotEqual(run(dict(cfg, **over), seed, vol=vol), base, over)

    def test_shipped_config_has_both_on(self):
        # the owner signed both switches off and ships them ON (config.json); OFF stays the base behaviour above
        cfg = json.loads((Path(__file__).resolve().parents[1] / 'config.json').read_text())
        self.assertIs(cfg.get('smc_incremental_structure'), True)
        self.assertIs(cfg.get('smc_luxalgo_ob_freshness'), True)

    def test_off_keeps_no_structure_state(self):
        e = SMCEngine([Instrument('X', daily_atr_pct=2.0)], {'smc_faithful_detectors': True})
        cs = walk(400, 7)
        e.load_historical_candles('X', cs[:300])
        for c in cs[300:]:
            e.process_candle('X', c)
        st = e.states['X']
        self.assertIsNone(st.structure)
        self.assertIsNone(st.structure_anchor)
        self.assertFalse(st.latest_break_by_time)


if __name__ == '__main__':
    unittest.main()
