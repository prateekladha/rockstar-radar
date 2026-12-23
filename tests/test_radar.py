from __future__ import annotations
import csv
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from radar.models import Candle, Instrument, Tick
from radar.engine import RadarEngine
from radar.selecting import compute_daily_profile, choose_top100, load_universe, SelectionError
from radar.fyers import RateLimiter
from radar.utils import IST, load_config, market_dt
from radar.demo import demo_engine

# These cases are written against 5-minute bars, so they pin that setting explicitly and stand as
# the regression guard that `use_one_minute_candles: false` behaves exactly as it always has.
# The 1-minute path has its own suite in test_one_minute_candles.py.
# use_level_engine pinned OFF here: these are formula / state-machine unit tests. The Level Engine
# (default ON in prod) is covered by tests/test_levels.py + tests/test_level_wiring.py.
# use_level_engine OFF + min-stop floor OFF: these test the formula / state-machine mechanics with
# exact numbers. The Level Engine (default ON) and the stop floor are covered by their own tests.
CFG = dict(load_config(), use_one_minute_candles=False, rvol_mode='per_bar', orb_rvol_mode='per_bar', use_level_engine=False,
           min_net_reward_risk=2.0,       # these tests were written for a 2:1 gate (the shipped default is lower)
           orb_min_stop_pct=0, orb_min_stop_atr_mult=0, orb_stop_beyond_liquidity=False,
           # fixtures use a breakout bar at 2.0x normal volume: keep the gate these tests were written for
           rvol_thresholds={'per_bar': {'watch': 1.0, 'ready': 1.25, 'confirm': 1.5},
                            'cumulative': {'watch': 1.0, 'ready': 1.1, 'confirm': 1.2}})
DAY = date(2026, 11, 4)
SYM = 'NSE:TEST-EQ'


def cd(t, o, h, l, c, v):
    return Candle(market_dt(DAY, t), o, h, l, c, v)


def engine(mode='SIMULATION', highs=None, lows=None, config=None):
    data = Instrument(SYM, 'Test', 120, 1.8, 1000,
                      highs or [1016, 1035], lows or [975, 990])
    e = RadarEngine([data], config or CFG, DAY, mode=mode)
    e.set_baseline(SYM, {'09:15': 10000, '09:20': 10000,
                         '09:25': 10000, '09:30': 10000, '09:35': 10000})
    return e


class RadarTests(unittest.TestCase):
    def test_opening_range_exact_first_five_minutes(self):
        e = engine()
        first = cd('09:15', 1000, 1004, 998, 1002, 20000)
        e.ingest_closed_bar(SYM, first, market_dt(DAY, '09:19') )
        self.assertIsNone(e.states[SYM].opening)
        e.ingest_closed_bar(SYM, first, market_dt(DAY, '09:20'))
        self.assertEqual((e.states[SYM].opening.high, e.states[SYM].opening.low), (1004, 998))

    def test_tick_never_confirms_breakout(self):
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.update_tick(Tick(SYM, 1005, market_dt(DAY, '09:23'), 25000, 1002),
                      market_dt(DAY, '09:23'))
        self.assertEqual(e.states[SYM].state, 'BREAKOUT_PENDING')
        self.assertIsNone(e.states[SYM].confirmed_at)

    def test_confirm_requires_closed_bar_with_rvol_and_vwap(self):
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        five = cd('09:20', 1002, 1007, 1001, 1005, 20000)
        e.ingest_closed_bar(SYM, five, market_dt(DAY, '09:24'))
        self.assertIsNone(e.states[SYM].confirmed_at)
        e.ingest_closed_bar(SYM, five, market_dt(DAY, '09:25'))
        self.assertEqual(e.states[SYM].state, 'CONFIRMED')

    def test_weak_rvol_blocks_confirmation(self):
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 2000), market_dt(DAY, '09:25'))
        self.assertIsNone(e.states[SYM].confirmed_at)

    def test_large_extension_blocks_confirmation(self):
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1025, 1001, 1020, 30000), market_dt(DAY, '09:25'))
        self.assertIsNone(e.states[SYM].confirmed_at)

    def test_risk_gate_rejects_close_target(self):
        e = engine(highs=[1006])
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        e.ingest_closed_bar(SYM, cd('09:25', 1005, 1007, 1003.7, 1004.7, 20000), market_dt(DAY, '09:30'))
        self.assertEqual(e.states[SYM].state, 'RISK_FAIL')

    def test_retest_requires_real_target_and_room(self):
        e = engine(highs=[1016])
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        e.ingest_closed_bar(SYM, cd('09:25', 1005, 1007, 1003.7, 1004.7, 20000), market_dt(DAY, '09:30'))
        self.assertEqual(e.states[SYM].state, 'RETEST_READY')
        self.assertGreater(e.states[SYM].net_rr, 2)

    def test_level_engine_falls_back_to_formula_when_no_confluence(self):
        # Same retest that reaches RETEST_READY above; with the Level Engine ON but no confluence found,
        # ORB FALLS BACK to the retest formula (still trades the retest) — not RISK_FAIL.
        # LEGACY switch orb_no_level_no_trade=false (the default since 2026-12-19 is RISK_FAIL - no real level, no trade:
        # tests/test_orb_true_retest.py)
        e = engine(highs=[1016], config=dict(CFG, use_level_engine=True, orb_no_level_no_trade=False))
        e._level_plan = lambda *a, **k: None   # force "no confluence found"
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        e.ingest_closed_bar(SYM, cd('09:25', 1005, 1007, 1003.7, 1004.7, 20000), market_dt(DAY, '09:30'))
        self.assertEqual(e.states[SYM].state, 'RETEST_READY')          # formula ticket stands
        self.assertIsNotNone(e.states[SYM].entry)

    def test_min_stop_floor_widens_a_hair_trigger_stop(self):
        # The structure stop would sit ~0.1% beyond the OR level; the floor widens it to at least
        # max(0.4%, 0.5 x daily_atr=0.9%) ~ 0.9% so it isn't a noise/slippage hair-trigger (ANGELONE).
        # 'atr_floor': the ATR part of the floor applies there only ('structure' floors at the % only since 2026-12-19,
        # audit O-A5: before, the two modes gave the same stop)
        e = engine(highs=[1050], config=dict(CFG, orb_min_stop_pct=0.4, orb_min_stop_atr_mult=0.5,
                                             orb_stop_mode='atr_floor'))
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        e.ingest_closed_bar(SYM, cd('09:25', 1005, 1007, 1003.7, 1004.7, 20000), market_dt(DAY, '09:30'))
        st = e.states[SYM]
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertGreaterEqual(abs(st.entry - st.stop) / st.entry, 0.0089)   # ~0.9% floor, not 0.1%

    def test_retest_ready_invalidated_when_price_runs_away(self):
        # A RETEST_READY is persistent; once price runs > retest_runaway_pct past the entry it's no longer
        # a clean fill, so it must flip to EXPIRED (not keep showing as tradeable).
        e = engine(config=dict(CFG, retest_runaway_pct=0.6))
        st = e.states[SYM]
        st.confirmed_side, st.state, st.entry = 'LONG', 'RETEST_READY', 1000.0
        st.confirmed_at = market_dt(DAY, '09:30')
        e._check_retest_runaway(st, cd('10:05', 1002, 1004, 1001, 1003, 1000))   # +0.3% — still fine
        self.assertEqual(st.state, 'RETEST_READY')
        e._check_retest_runaway(st, cd('10:10', 1008, 1012, 1007, 1010, 1000))   # +1.0% — ran away
        self.assertEqual(st.state, 'EXPIRED')

    def test_retest_ready_invalidated_when_price_reverses_past_stop(self):
        # Mirror of the runaway case: a RETEST_READY whose price REVERSES back past its own stop (the
        # breakout failed after becoming retest-ready) must flip to RETRACTED, not keep showing tradeable.
        e = engine(config=dict(CFG, retest_reversal_invalidate=True))
        st = e.states[SYM]
        st.confirmed_side, st.state, st.entry, st.stop = 'LONG', 'RETEST_READY', 1000.0, 995.0
        st.confirmed_at = market_dt(DAY, '09:30')
        e._check_retest_reversal(st, cd('10:05', 998, 999, 996, 997, 1000))   # close 997 > stop — still ready
        self.assertEqual(st.state, 'RETEST_READY')
        e._check_retest_reversal(st, cd('10:10', 996, 997, 992, 993, 1000))   # close 993 < stop — reversed
        self.assertEqual(st.state, 'RETRACTED')

    def test_retest_reversal_invalidation_can_be_disabled(self):
        e = engine(config=dict(CFG, retest_reversal_invalidate=False))
        st = e.states[SYM]
        st.confirmed_side, st.state, st.entry, st.stop = 'LONG', 'RETEST_READY', 1000.0, 995.0
        st.confirmed_at = market_dt(DAY, '09:30')
        e._check_retest_reversal(st, cd('10:10', 996, 997, 992, 993, 1000))   # closed past stop but flag off
        self.assertEqual(st.state, 'RETEST_READY')

    def test_decision_record_exposes_blocking_gate(self):
        # P3 live observability: every radar row carries a structured 'decision' with the blocking gate
        # + each gate's value vs threshold, so "why is X stuck?" is queryable, not just a prose reason.
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        d = e.snapshot(market_dt(DAY, '09:30'))['all'][0]['decision']
        for k in ('blocked_by', 'rvol', 'rvol_thresholds', 'or_width_pct', 'net_rr', 'min_rr'):
            self.assertIn(k, d)
        self.assertIn(d['blocked_by'], (None, 'awaiting_breakout', 'rvol_below_watch', 'or_width',
                                        'reward_risk', 'no_opening_range', 'failed', 'expired', 'retracted'))

    def test_confirmed_carries_breakout_ticket(self):
        # A CONFIRMED breakout whose net-R:R clears the gate must carry an entry/stop/target so
        # trigger=CONFIRMED can enter on the breakout itself (not only on a later retest).
        e = engine(highs=[1020])            # target far enough above the 1005 breakout to clear 2:1
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1007, 1001, 1005, 20000), market_dt(DAY, '09:25'))
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual(st.entry, 1004)                 # a LIMIT at the OR edge (was the confirming close, 1005)
        self.assertAlmostEqual(st.stop, 1000.4995, places=3)  # structural, below the OR high
        self.assertEqual(st.target, 1020)
        self.assertGreater(st.net_rr, 2)

    def test_live_rule_puts_the_stop_beyond_the_far_side_of_the_range(self):
        # The ORB rule in config.json: the stop sits past the OPPOSITE edge of the opening range (below the
        # range low for a long), so a dip back through the whole range does not stop the trade out.
        self.assertTrue(load_config()['orb_stop_beyond_liquidity'])
        e = engine(highs=[1040], config=dict(CFG, orb_stop_beyond_liquidity=True))
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1007, 1001, 1005, 20000), market_dt(DAY, '09:25'))
        st = e.states[SYM]
        self.assertEqual((st.state, st.entry), ('CONFIRMED', 1004))   # a LIMIT at the OR edge (was 1005)
        self.assertLess(st.stop, 998)                    # beyond the range LOW, not just under the range high
        self.assertAlmostEqual(st.stop, 998 * (1 - 0.0005), places=3)
        self.assertGreater(st.net_rr, 2)                 # the wider stop still has to clear the 2:1 gate

    def test_confirmed_no_ticket_when_rr_fails(self):
        # A CONFIRMED breakout whose nearest target is too close to clear 2:1 must leave the ticket
        # UNSET and stay CONFIRMED — the pre-fix behaviour: it waits for a tighter-risk retest entry.
        e = engine(highs=[1010])            # target only ~5 pts above a ~5-pt risk -> net R:R < 2
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1007, 1001, 1005, 20000), market_dt(DAY, '09:25'))
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertIsNone(st.entry)
        self.assertIsNone(st.stop)

    def test_failed_retest(self):
        e = engine()
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1006, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        e.ingest_closed_bar(SYM, cd('09:25', 1005, 1005.5, 999.5, 1000, 20000), market_dt(DAY, '09:30'))
        self.assertEqual(e.states[SYM].state, 'FAILED')

    def test_stale_feed_fail_closed(self):
        e = engine('LIVE')
        e.ingest_closed_bar(SYM, cd('09:15', 1000, 1004, 998, 1002, 20000), market_dt(DAY, '09:20'))
        old = market_dt(DAY, '09:21')
        e.update_tick(Tick(SYM, 1005, old, 50000, 1002), received_at=market_dt(DAY, '09:24'))
        self.assertIsNone(e.states[SYM].last_tick)
        e.ingest_closed_bar(SYM, cd('09:20', 1002, 1007, 1001, 1005, 30000), market_dt(DAY, '09:25'))
        self.assertIsNone(e.states[SYM].confirmed_at)

    def test_history_no_lookahead_selection(self):
        day0 = date(2026, 10, 1)
        days = [day0 + timedelta(days=i) for i in range(25)]
        data = [Candle(market_dt(d, '09:15'), 1000, 1010, 990, 1000, 1000000)
                for d in days]
        data[-1] = Candle(data[-1].at, 1000, 1500, 1, 1500, 1000000000)
        p = compute_daily_profile(SYM, 'Test', data, days[-1])
        self.assertEqual(p.previous_close, 1000)
        self.assertLess(p.median_turnover_cr, 200)

    def test_selection_limits_and_pin(self):
        cfg=dict(CFG,max_symbols=100,max_industry_members=25,morning_pins=['KEEP'])
        profiles=[Instrument('NSE:KEEP-EQ','Pinned',25,1.4,300,selection_score=1)]
        profiles += [Instrument(f'NSE:T{i}-EQ', f'I{i%10}', 40, 1.7, 400, selection_score=1000-i)
                     for i in range(150)]
        result=choose_top100(profiles,cfg)
        self.assertEqual(len(result),100)
        self.assertEqual(result[0].symbol,'NSE:KEEP-EQ')

    def test_price_filter(self):
        cfg=dict(CFG,max_symbols=2,max_industry_members=10)
        inputs=[Instrument('NSE:A-EQ','A',100,1.6,200,selection_score=100),
                Instrument('NSE:B-EQ','B',100,1.6,199,selection_score=1000),
                Instrument('NSE:C-EQ','C',100,1.6,500,selection_score=80)]
        selected=choose_top100(inputs,cfg)
        self.assertNotIn('NSE:B-EQ',[x.symbol for x in selected])

    def test_demo_100_no_broker_needed(self):
        e=demo_engine(CFG)
        snap=e.snapshot()
        self.assertEqual(snap['monitored'],100)
        self.assertEqual(snap['mode'],'SIMULATION')
        self.assertTrue(any(x['state']=='RETEST_READY' for x in snap['top5']))

    def test_ws_cap_not_exceeded(self):
        self.assertEqual(CFG['max_symbols'],100)

if __name__=='__main__':
    unittest.main()
