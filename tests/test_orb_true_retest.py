"""ORB owner decisions of 2026-12-19 and the remaining ORB audit fixes, driven through the engine's real ingest path.

1  TRUE RETEST (`orb_true_retest`): RETEST_READY only when a bar after the breakout TRADES BACK TO the OR edge (low <= ORH
   for a long, high >= ORL for a short; `orb_retest_touch_pct` widens the touch) and closes back on the breakout side.
2  ENTRY = LIMIT AT THE OR EDGE (`orb_entry_limit_at_level`): the ticket entry is the retest level, R:R is computed from
   it, the order engine sends ORB tickets as LIMIT orders (live and paper), paper fills only when the price trades
   THROUGH the limit (`paper_orb_limit_fill_through`), an unfilled limit ends at the new-trade cutoff
   (`orb_limit_expire_at_entry_cutoff`).
3  NO REAL LEVEL => NO TRADE (`orb_no_level_no_trade`): no made-up target; RISK_FAIL with an honest reason.
4  STOP FIRST, THEN TARGET (`orb_stop_before_target`): the far-side stop is applied inside price_trade before the target
   is chosen, and farther levels are tried (audit O-A3).
5  O-A5 'structure' differs from 'atr_floor'; O-B3 late official copy of an earlier bar; O-B4 a retest is priced from the
   bars up to it; O-B5 a breakout whose retest window runs past the signal window is EXPIRED.
"""
import json
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar import levels as level_engine
from radar.engine import RadarEngine
from radar.levels import ConfluenceZone, RESISTANCE, SUPPORT, price_trade
from radar.models import Candle, Instrument, Tick
from radar.rvol import synthetic_baseline
from radar.utils import IST, load_config

D = date(2026, 12, 9)
OR = (100, 100.5, 99.5, 100.2, 50000)              # ORH 100.5, ORL 99.5
BRK = (100.2, 100.9, 100.1, 100.8, 400000)         # closes 0.3% above ORH on heavy volume
NEAR = (100.8, 100.9, 100.55, 100.7, 50000)        # low 0.05% ABOVE ORH: the old rule called this a retest
TOUCH = (100.8, 100.9, 100.45, 100.7, 50000)       # trades back through ORH, closes above it: a true retest
BACK_IN = (100.8, 100.9, 100.4, 100.45, 50000)     # touches, closes just under ORH (inside the tolerance): keep waiting
FAILS = (100.8, 100.9, 100.0, 100.1, 50000)        # closes back inside the range beyond the tolerance
RUNAWAY = (100.7, 103.0, 100.7, 103.0, 50000)
COLLAPSE = (100.7, 100.7, 98.0, 98.0, 50000)
QUIET = (100.7, 100.9, 100.6, 100.8, 50000)
INSIDE = (100.1, 100.3, 99.9, 100.1, 10000)


def T(h, m):
    return datetime(2026, 12, 9, h, m, tzinfo=IST)


def slots():
    out, t = {}, T(9, 15)
    while t < T(15, 30):
        out[t.strftime('%H:%M')] = 10000
        t += timedelta(minutes=5)
    return out


def mk(over=None, res=(104.0,), sup=(96.0,), mode='BACKTEST'):
    """The SHIPPED rules (config.json), with the level engine and the far-side stop off unless a case turns them on."""
    cfg = dict(load_config(), orb_rvol_mode='per_bar', min_net_reward_risk=0.5, use_one_minute_candles=False, use_level_engine=False, orb_stop_beyond_liquidity=False)
    cfg.update(over or {})
    ins = Instrument('X', daily_atr_pct=2.0, median_turnover_cr=100, previous_close=100,
                     resistance=list(res), support=list(sup), previous_high=101.5, previous_low=98.5)
    e = RadarEngine([ins], cfg, D, mode=mode)
    e.set_baseline('X', synthetic_baseline(slots()))
    return e


def feed(e, bars, prov=False, start=(9, 15), tick=False, wall_shift=timedelta(0)):
    t = T(*start)
    for o, h, l, c, v in bars:
        obs = t + timedelta(minutes=5, seconds=5) + wall_shift
        if tick:
            e.states['X'].last_tick = Tick('X', c, obs - timedelta(seconds=2))
        e.ingest_closed_bar('X', Candle(t, o, h, l, c, v), observed_at=obs, provisional=prov)
        t += timedelta(minutes=5)


def states(e):
    return [ev.state for ev in e.events]


class TrueRetest(unittest.TestCase):
    def test_a_bar_that_never_reached_the_edge_is_not_a_retest(self):
        e = mk()
        feed(e, [OR, BRK, NEAR])
        st = e.states['X']
        self.assertEqual(st.state, 'CONFIRMED')            # still waiting: price never came back to ORH
        self.assertNotIn('RETEST_READY', states(e))

    def test_the_old_rule_is_one_switch_away(self):
        e = mk({'orb_true_retest': False, 'orb_entry_limit_at_level': False})
        feed(e, [OR, BRK, NEAR])
        self.assertEqual(e.states['X'].state, 'RETEST_READY')
        self.assertEqual(e.states['X'].entry, 100.7)       # the old entry: the retest close

    def test_trading_back_to_the_edge_and_closing_above_is_the_retest(self):
        e = mk()
        feed(e, [OR, BRK, NEAR, TOUCH])                    # waits through NEAR, retests on TOUCH
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertEqual(st.retest_bar_ts, int(T(9, 30).timestamp()))
        self.assertIn('traded back to the OR edge 100.50', st.reason)

    def test_a_touch_that_closes_under_the_edge_is_not_a_retest_yet(self):
        e = mk()
        feed(e, [OR, BRK, BACK_IN])
        self.assertEqual(e.states['X'].state, 'CONFIRMED')
        feed(e, [TOUCH], start=(9, 30))
        self.assertEqual(e.states['X'].state, 'RETEST_READY')

    def test_closing_back_inside_the_range_still_fails_it(self):
        e = mk()
        feed(e, [OR, BRK, FAILS])
        self.assertEqual(e.states['X'].state, 'FAILED')

    def test_touch_tolerance_from_config(self):
        e = mk({'orb_retest_touch_pct': 0.1})              # a low within 0.1% above ORH counts
        feed(e, [OR, BRK, NEAR])
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertAlmostEqual(st.entry, 100.5 * 1.001)    # the limit sits where such a touch fills

    def test_short_side_mirror(self):
        e = mk(sup=(95.0,))
        brk = (99.8, 99.9, 99.2, 99.25, 400000)
        feed(e, [OR, brk, (99.25, 99.45, 99.2, 99.3, 50000)])          # high 99.45 < ORL 99.5: no retest
        self.assertEqual(e.states['X'].state, 'CONFIRMED')
        feed(e, [(99.3, 99.55, 99.2, 99.3, 50000)], start=(9, 30))    # trades back up to ORL, closes below it
        st = e.states['X']
        self.assertEqual((st.state, st.side, st.entry), ('RETEST_READY', 'SHORT', 99.5))


class LimitEntryAtTheLevel(unittest.TestCase):
    def test_entry_is_the_or_edge_and_rr_is_computed_from_it(self):
        e = mk()
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual(st.entry, 100.5)
        self.assertEqual(st.target, 104.0)
        self.assertAlmostEqual(st.net_rr, level_engine.net_rr(100.5, st.stop, 104.0, 'LONG',
                                                               e.config['estimated_roundtrip_cost_pct']))
        self.assertIn('LIMIT entry 100.50 at the OR edge', st.reason)
        self.assertEqual(e.events[-1].entry, 100.5)        # the signal carries the limit price

    def test_level_engine_keeps_the_entry_at_the_edge(self):
        e = mk({'use_level_engine': True, 'min_net_reward_risk': 0.5}, res=(104.0,))
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual(st.entry, 100.5)                  # never snapped to some other level

    def test_invalidation_still_works_on_the_new_entry(self):
        e = mk()
        feed(e, [OR, BRK, TOUCH, QUIET])
        self.assertEqual(e.states['X'].state, 'RETEST_READY')
        feed(e, [RUNAWAY], start=(9, 35))
        self.assertEqual(e.states['X'].state, 'EXPIRED')
        e = mk()
        feed(e, [OR, BRK, TOUCH, COLLAPSE])
        self.assertEqual(e.states['X'].state, 'RETRACTED')

    def test_live_provisional_then_official_copy(self):
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK, TOUCH], prov=True, start=(9, 20), tick=True)
        st = e.states['X']
        self.assertEqual((st.state, st.retest_provisional, st.entry), ('RETEST_READY', True, 100.5))
        feed(e, [BRK, TOUCH], start=(9, 20), tick=True)
        self.assertEqual((st.state, st.retest_provisional, st.entry), ('RETEST_READY', False, 100.5))
        feed(e, [COLLAPSE], prov=True, start=(9, 30), tick=True)
        self.assertEqual(st.state, 'RETEST_READY')         # a live bar only asks for the official copy
        self.assertTrue(e.pending_reconcile('X'))
        feed(e, [COLLAPSE], start=(9, 30), tick=True)
        self.assertEqual(st.state, 'RETRACTED')

    def test_late_first_sighting_of_a_true_retest_is_expired(self):
        # live copy never reached the edge (no verdict); the official copy did, but arrives half an hour later
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK], prov=True, start=(9, 20), tick=True)
        feed(e, [BRK], start=(9, 20), tick=True)
        feed(e, [NEAR], prov=True, start=(9, 25), tick=True)
        self.assertEqual(e.states['X'].state, 'CONFIRMED')
        feed(e, [TOUCH], start=(9, 25), tick=True, wall_shift=timedelta(minutes=30))
        st = e.states['X']
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIn('too late', st.reason)
        self.assertIsNone(st.entry)


class NoRealLevelNoTrade(unittest.TestCase):
    def _no_levels(self, over=None):
        e = mk(dict({'use_level_engine': True, 'min_net_reward_risk': 0.5}, **(over or {})), res=(), sup=())
        e.states['X'].info.previous_high = e.states['X'].info.previous_low = 0
        feed(e, [OR, BRK, TOUCH])
        return e, e.states['X']

    def test_no_level_ahead_is_risk_fail_with_an_honest_reason(self):
        e, st = self._no_levels()
        self.assertEqual(st.state, 'RISK_FAIL')
        self.assertIsNone(st.target)
        self.assertFalse(st.target_synthetic)
        self.assertTrue(st.reason.startswith('No real level ahead'), st.reason)
        self.assertNotIn('RETEST_READY', states(e))
        self.assertNotIn('supports', st.reason)

    def test_legacy_switch_restores_the_made_up_target(self):
        e, st = self._no_levels({'orb_no_level_no_trade': False})
        self.assertTrue(st.target_synthetic)                 # a target AT the minimum (tradeable or a float hair under)
        self.assertIsNotNone(st.target)

    def test_a_real_level_that_fails_the_minimum_names_it(self):
        e = mk({'use_level_engine': True, 'min_net_reward_risk': 5.0}, res=(101.5,), sup=())
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual(st.state, 'RISK_FAIL')
        self.assertIn('No real level ahead clears net R:R 5', st.reason)
        self.assertIsNotNone(st.net_rr)
        self.assertLess(st.net_rr, 5.0)

    def test_formula_reason_does_not_claim_a_level_that_is_not_there(self):
        e = mk(res=(), sup=())
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual(st.state, 'RISK_FAIL')
        self.assertEqual(st.reason, 'No known prior-session level above the entry')

    def test_price_trade_makes_no_target_up(self):
        zones = [ConfluenceZone(97.9, 98.1, 98.0, SUPPORT, 2.0, [])]
        plan = price_trade('LONG', 100.0, zones, atr=2.0, config={'min_net_reward_risk': 2.0})
        self.assertEqual(plan.targets, [])
        self.assertIsNone(plan.rr)
        self.assertIsNone(plan.nearest_target)
        self.assertFalse(plan.target_synthetic)


class StopFirstThenTarget(unittest.TestCase):
    ZONES = [ConfluenceZone(98.9, 99.1, 99.0, SUPPORT, 2.0, []),
             ConfluenceZone(101.5, 101.6, 101.55, RESISTANCE, 2.0, []),
             ConfluenceZone(104.0, 104.1, 104.05, RESISTANCE, 2.0, [])]
    CFG = {'min_net_reward_risk': 0.5, 'estimated_roundtrip_cost_pct': 0.15, 'orb_min_stop_pct': 0.4}

    def test_target_is_chosen_against_the_far_stop_and_a_farther_level_is_tried(self):
        near = price_trade('LONG', 100.0, self.ZONES, atr=1.0, config=self.CFG)
        self.assertEqual(near.targets, [101.5])                       # against the zone stop, the near level passes
        far = price_trade('LONG', 100.0, self.ZONES, atr=1.0, config=self.CFG, far_stop=97.0)
        self.assertEqual(far.stop, 97.0)
        self.assertEqual(far.targets, [104.0])                        # 101.5 fails against 97: the next one is tried
        self.assertTrue(level_engine.rr_meets(far.rr, 0.5))

    def test_build_trade_plan_applies_the_far_stop_first(self):
        from tests.test_levels import c
        candles = [c(i, 100 + 0.01 * i, 100.3 + 0.01 * i, 99.7 + 0.01 * i, 100 + 0.01 * i, 1000) for i in range(20)]
        kw = dict(direction='LONG', price=100.5, candles=candles, fixed_entry=True, or_high=100.5, or_low=99.5,
                  extra_levels=[level_engine.Level(101.2, 'MTF', RESISTANCE, 1.0),
                                level_engine.Level(103.5, 'MTF', RESISTANCE, 1.0)])
        cfg = {'min_net_reward_risk': 0.5, 'orb_stop_beyond_liquidity': True, 'use_level_engine': True}
        new = level_engine.build_trade_plan(config=cfg, **kw)
        self.assertAlmostEqual(new.stop, 99.5 * (1 - 0.0005))
        self.assertTrue(new.targets and level_engine.rr_meets(new.rr, 0.5))
        old = level_engine.build_trade_plan(config=dict(cfg, orb_stop_before_target=False,
                                                        orb_no_level_no_trade=False), **kw)
        self.assertAlmostEqual(old.stop, new.stop)
        self.assertLess(old.targets[0], new.targets[0])            # the old order kept the near target ...
        self.assertFalse(level_engine.rr_meets(old.rr, 0.5))      # ... and failed the gate with it

    def test_fixed_entry_is_never_snapped(self):
        zones = [ConfluenceZone(99.6, 99.7, 99.65, SUPPORT, 3.0, []),
                 ConfluenceZone(105.9, 106.1, 106.0, RESISTANCE, 2.0, [])]
        self.assertAlmostEqual(price_trade('LONG', 100.0, zones, atr=2.0, config=self.CFG).entry, 99.7)
        self.assertEqual(price_trade('LONG', 100.0, zones, atr=2.0, config=self.CFG, fixed_entry=True).entry, 100.0)


class StopModes(unittest.TestCase):
    def test_structure_and_atr_floor_differ(self):
        out = {}
        for mode in ('structure', 'atr_floor'):
            e = mk({'orb_stop_mode': mode})
            feed(e, [OR, BRK, TOUCH])
            st = e.states['X']
            out[mode] = (st.entry - st.stop) / st.entry * 100
        self.assertAlmostEqual(out['structure'], 0.4, places=6)    # the % floor only (daily ATR 2%: no ATR floor)
        self.assertAlmostEqual(out['atr_floor'], 1.0, places=6)    # 0.5 x daily ATR


class LateOfficialCopyOfAnEarlierBar(unittest.TestCase):
    """O-B3: N+1's live copy gave no verdict, N+2's live copy fired the retest; N+1's official copy arrives late."""

    def _setup(self):
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK, NEAR, TOUCH], prov=True, start=(9, 20), tick=True)
        st = e.states['X']
        self.assertEqual((st.state, st.retest_provisional), ('RETEST_READY', True))
        feed(e, [BRK], start=(9, 20), tick=True, wall_shift=timedelta(minutes=11))
        return e, st

    def test_an_earlier_close_back_inside_the_range_fails_the_breakout(self):
        e, st = self._setup()
        feed(e, [FAILS], start=(9, 25), tick=True, wall_shift=timedelta(minutes=6))
        self.assertEqual(st.state, 'FAILED')
        self.assertIsNone(st.entry)
        self.assertEqual(states(e)[-1], 'FAILED')

    def test_an_earlier_quiet_or_retest_bar_changes_nothing(self):
        e, st = self._setup()
        feed(e, [NEAR], start=(9, 25), tick=True, wall_shift=timedelta(minutes=6))
        self.assertEqual((st.state, st.entry), ('RETEST_READY', 100.5))

    def test_switch_off_ignores_it_as_before(self):
        e, st = self._setup()
        e.config = dict(e.config, orb_late_copy_rejudges=False)
        feed(e, [FAILS], start=(9, 25), tick=True, wall_shift=timedelta(minutes=6))
        self.assertEqual(st.state, 'RETEST_READY')


class RetestPricedFromItsOwnBars(unittest.TestCase):
    """O-B4: the official copy of a provisional retest re-prices the ticket from bars up to the retest bar only."""

    def test_plan_uses_candles_up_to_the_retest_bar(self):
        seen = []
        real = level_engine.build_trade_plan

        def spy(**kw):
            seen.append(max(c.at for c in kw['candles']))
            return real(**kw)

        e = mk({'use_level_engine': True, 'min_net_reward_risk': 0.5}, mode='LIVE')
        feed(e, [OR], tick=True)
        with patch.object(level_engine, 'build_trade_plan', side_effect=spy):
            feed(e, [BRK, TOUCH, QUIET, QUIET], prov=True, start=(9, 20), tick=True)
            feed(e, [BRK, TOUCH], start=(9, 20), tick=True, wall_shift=timedelta(minutes=10, seconds=10))
        self.assertTrue(seen)
        self.assertTrue(all(t == T(9, 25) for t in seen), seen)


class BreakoutAtTheEndOfTheWindow(unittest.TestCase):
    """O-B5: a breakout at 14:55 must not stay CONFIRMED all afternoon."""

    def _run(self, over=None):
        e = mk(dict({'new_signals_stop': '15:00', 'retest_expiry_minutes': 20}, **(over or {})))
        t, bars = T(9, 20), [OR]
        while t < T(14, 55):
            bars.append(INSIDE)
            t += timedelta(minutes=5)
        bars += [BRK] + [QUIET] * 4 + [QUIET, QUIET]                 # 14:55 breakout; 15:00..15:15; 15:20, 15:25
        feed(e, bars)
        return e, e.states['X']

    def test_expired_when_the_window_closes(self):
        e, st = self._run()
        self.assertEqual(st.confirmed_at, T(15, 0))
        self.assertEqual(st.state, 'EXPIRED')
        self.assertEqual(states(e).count('EXPIRED'), 1)

    def test_switch_off_keeps_the_old_behaviour(self):
        e, st = self._run({'orb_expire_at_window_close': False})
        self.assertEqual(st.state, 'CONFIRMED')


class ShippedConfig(unittest.TestCase):
    def test_new_rules_are_on_in_config_json(self):
        cfg = json.load(open('config.json'))
        for k in ('orb_true_retest', 'orb_entry_limit_at_level', 'orb_no_level_no_trade', 'orb_stop_before_target',
                  'orb_plan_from_retest_bar', 'orb_late_copy_rejudges', 'orb_expire_at_window_close',
                  'orb_limit_expire_at_entry_cutoff', 'paper_orb_limit_fill_through'):
            self.assertIs(cfg[k], True, k)
        self.assertEqual(cfg['orb_retest_touch_pct'], 0.0)


# ------------------------------------------------------------------------------------------- order engine
from server import order_engine as oe                         # noqa: E402
from server.models import Base, Household, Order, Settings, User   # noqa: E402

NOW = datetime(2026, 12, 15, 10, 30, tzinfo=IST)
OCFG = dict(json.load(open('config.json')), paper_margin_gate=False, orb_auto_top_n=0, orb_no_entry_start='', orb_no_entry_end='')  # window: ShippedOrbWindowTest


class OrderEngineLimit(unittest.TestCase):
    def test_orb_tickets_are_limit_orders(self):
        self.assertEqual(oe._orb_order_type(OCFG), 'limit')
        self.assertEqual(oe._orb_order_type(dict(OCFG, orb_entry_limit_at_level=False)), 'market')

    def _o(self, side='LONG', source='auto', order_type='limit'):
        return Order(side=side, entry=100.0, stop=98.0 if side == 'LONG' else 102.0, status='pending', qty=10,
                     mode='paper', source=source, order_type=order_type)

    def test_paper_orb_limit_fills_only_when_price_trades_through(self):
        o = self._o()
        self.assertFalse(oe.process_paper(o, 100.0, OCFG))    # a print AT the level proves nothing
        self.assertEqual(o.status, 'pending')
        self.assertTrue(oe.process_paper(o, 99.95, OCFG))
        self.assertEqual((o.status, o.fill_price), ('open', 100.0))   # filled AT the limit, never better/worse
        s = self._o(side='SHORT')
        self.assertFalse(oe.process_paper(s, 100.0, OCFG))
        self.assertTrue(oe.process_paper(s, 100.05, OCFG))
        self.assertEqual(s.fill_price, 100.0)

    def test_other_orders_and_the_switch_keep_the_touch_rule(self):
        self.assertTrue(oe.process_paper(self._o(source='manual'), 100.0, OCFG))
        self.assertTrue(oe.process_paper(self._o(order_type='market'), 100.0, OCFG))
        self.assertTrue(oe.process_paper(self._o(), 100.0, dict(OCFG, paper_orb_limit_fill_through=False)))


class OrderEngineDb(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode='paper', auto_paper_trade=1)
        self.db.add(self.u); self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 500000, 'risk_pct': 1.0}))
        self.db.commit()
        oe._VERDICTS_SAVED.clear(); oe._VERDICTS_LOADED['day'] = None
        oe._SKIPPED_OLD.update(day=None, seen=set()); oe._ENTRY_COOLDOWN.clear()
        oe._ORB_LIMIT_CANCEL_SENT.clear(); oe._ORB_CANCEL_TIMES.clear(); oe._ORB_UNREADABLE_SINCE.clear()
        self.now = NOW
        self.rows = []
        for p in (patch('radar.utils.now_ist', side_effect=lambda: self.now),
                  patch('radar.utils.load_config', return_value=OCFG),
                  patch.object(oe.scanners, 'radar_state', side_effect=lambda db, u: {'data_mode': 'live', 'all': self.rows}),
                  patch.object(oe.scanners, 'smc_state', side_effect=lambda db, u: {'opportunities': []}),
                  patch.object(oe, '_parity_ctx', return_value=(None, None, 0.0, set()))):
            p.start(); self.addCleanup(p.stop)

    def test_auto_trade_sends_the_orb_ticket_as_a_limit_at_its_entry(self):
        self.rows = [{'symbol': 'NSE:AAA-EQ', 'state': 'RETEST_READY', 'side': 'LONG', 'entry': 100.5, 'stop': 99.4,
                      'target': 104.0, 'price': 100.9, 'turnover_cr': 900, 'signal_age_sec': 20, 'source': 'AUTO',
                      'provisional': False}]
        self.assertEqual(oe._auto_trade(self.db), 1)
        o = self.db.query(Order).one()
        self.assertEqual((o.order_type, o.entry, o.status), ('limit', 100.5, 'pending'))

    def _pending(self, mode='paper', source='auto', order_type='limit', broker_id=None):
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.4, status='pending',
                  mode=mode, sim=0, source=source, order_type=order_type, broker_order_id=broker_id,
                  created_at=datetime(2026, 12, 15, 4, 0))          # 09:30 IST the same day
        self.db.add(o); self.db.commit()
        return o

    def test_unfilled_orb_limit_ends_at_the_new_trade_cutoff(self):
        o = self._pending()
        smc = self._pending(source='auto_smc')
        self.now = NOW.replace(hour=14, minute=29)
        self.assertEqual(oe._expire_orb_limits(self.db, OCFG), 0)
        self.now = NOW.replace(hour=14, minute=30)
        self.assertEqual(oe._expire_orb_limits(self.db, OCFG), 1)
        self.db.expire_all()
        self.assertEqual(o.status, 'cancelled')
        self.assertIn('new-trade cutoff', o.note)
        self.assertEqual(smc.status, 'pending')                   # other strategies: untouched

    def test_live_limit_is_cancelled_at_the_broker_and_the_row_follows_the_book(self):
        o = self._pending(mode='live', broker_id='B1')
        self.now = NOW.replace(hour=14, minute=31)
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), \
                patch.object(oe, '_cancel_live_entry') as cancel:
            self.assertEqual(oe._expire_orb_limits(self.db, OCFG), 1)
            self.assertEqual(oe._expire_orb_limits(self.db, OCFG), 0)     # not re-sent every pass
        cancel.assert_called_once()
        self.db.expire_all()
        self.assertEqual(o.status, 'pending')                             # _sync_live settles it from the book

    def test_switch_off_leaves_it_to_the_square_off(self):
        o = self._pending()
        self.now = NOW.replace(hour=14, minute=45)
        self.assertEqual(oe._expire_orb_limits(self.db, dict(OCFG, orb_limit_expire_at_entry_cutoff=False)), 0)
        self.assertEqual(o.status, 'pending')



# ------------------------------------------------------------------------------- review round 2 (2026-12-19)
class EngineRound2(unittest.TestCase):
    def test_confirmed_ticket_is_a_limit_at_the_or_edge(self):
        e = mk()
        feed(e, [OR, BRK])
        st = e.states['X']
        self.assertEqual((st.state, st.entry), ('CONFIRMED', 100.5))
        e = mk({'orb_entry_limit_at_level': False})
        feed(e, [OR, BRK])
        self.assertEqual(e.states['X'].entry, 100.8)                   # legacy: the breakout close

    def test_formula_tries_farther_levels_against_the_final_stop(self):
        e = mk({'min_net_reward_risk': 1.0}, res=(101.0, 104.0))
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual((st.state, st.target), ('RETEST_READY', 104.0))
        e = mk({'min_net_reward_risk': 1.0, 'orb_stop_before_target': False}, res=(101.0, 104.0))
        feed(e, [OR, BRK, TOUCH])
        self.assertEqual((e.states['X'].state, e.states['X'].target), ('RISK_FAIL', 101.0))

    def test_formula_reason_names_the_nearest_when_none_clears(self):
        e = mk({'min_net_reward_risk': 50.0}, res=(101.0, 104.0))
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertEqual(st.state, 'RISK_FAIL')
        self.assertIn('No prior-session level ahead clears net R:R 50: the nearest, 101.00', st.reason)

    def test_structure_floor_has_its_own_switch(self):
        e = mk({'orb_stop_mode': 'structure', 'orb_structure_floor_pct_only': False})
        feed(e, [OR, BRK, TOUCH])
        st = e.states['X']
        self.assertAlmostEqual((st.entry - st.stop) / st.entry * 100, 1.0, places=6)   # the old ATR floor


class OrderEngineRound2(OrderEngineDb):
    ROW = {'symbol': 'NSE:AAA-EQ', 'state': 'RETEST_READY', 'side': 'LONG', 'entry': 100.5, 'stop': 99.4,
           'target': 104.0, 'price': 100.9, 'turnover_cr': 900, 'signal_age_sec': 20, 'source': 'AUTO',
           'provisional': False}

    def _place(self, **kw):
        self.rows = [dict(self.ROW, **kw)]
        return oe._auto_trade(self.db)

    def test_working_limit_is_cancelled_when_the_setup_is_withdrawn(self):
        self._place()
        o = self.db.query(Order).one()
        self.rows = [dict(self.ROW, state='RETEST_READY', provisional=True)]       # not official yet: nothing
        self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 0)
        self.rows = []                                                           # not on the radar: unknown
        self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 0)
        self.rows = [dict(self.ROW, state='EXPIRED', entry=None, stop=None)]
        self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 1)
        self.db.expire_all()
        self.assertEqual((o.status, o.exit_reason), ('cancelled', 'withdrawn'))
        self.assertIsNone(o.fill_price)

    def test_live_withdrawal_cancels_at_the_broker_and_the_row_follows_the_book(self):
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.4,
                  status='pending', mode='live', sim=0, source='auto', order_type='limit', broker_order_id='B1',
                  created_at=datetime(2026, 12, 15, 4, 0))
        self.db.add(o); self.db.commit()
        self.rows = [dict(self.ROW, state='RETRACTED', entry=None, stop=None)]
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(oe, '_cancel_live_entry') as c:
            self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 1)
            self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 0)        # throttled
        c.assert_called_once()
        self.db.expire_all()
        self.assertEqual(o.status, 'pending')

    def test_a_newer_ticket_replaces_the_resting_limit_never_stacks(self):
        self._place(stop=99.0)
        self.assertEqual(self._place(stop=99.0), 0)                              # the same ticket: kept as it is
        self.assertEqual(self._place(stop=99.4), 1)                              # a different stop: replaced
        rows = sorted((o.status, o.stop, o.exit_reason) for o in self.db.query(Order).all())
        self.assertEqual(rows, [('cancelled', 99.0, 'replaced'), ('pending', 99.4, None)])

    def test_live_replacement_cancels_first_and_places_later(self):
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.0,
                  status='pending', mode='paper', sim=0, source='auto', order_type='limit',
                  note='Auto trade. ' + oe._orb_sig_tag(100.5, 99.0), created_at=datetime(2026, 12, 15, 4, 0))
        self.db.add(o); self.db.commit()
        o.mode = 'live'; o.broker_order_id = 'B1'; self.db.commit()
        with patch.object(oe, '_book', return_value=('live', 0)), patch.object(oe, '_cancel_orb_limit_live') as c:
            self.assertEqual(self._place(stop=99.4), 0)
        c.assert_called_once()
        self.assertEqual(self.db.query(Order).count(), 1)

    def test_semi_ticket_ends_at_the_new_trade_cutoff_and_cannot_be_confirmed_after_it(self):
        import asyncio
        from server.routers import trading
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.4,
                  status='awaiting', mode='paper', sim=0, source='auto', order_type='limit',
                  created_at=datetime(2026, 12, 15, 4, 0))
        self.db.add(o); self.db.commit()
        self.rows = [dict(self.ROW)]
        self.now = NOW.replace(hour=14, minute=30)
        r = asyncio.run(trading.confirm_order(o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('new-trade cutoff', r.body.decode())
        self.assertEqual(oe._expire_awaiting(self.db), 1)
        self.db.expire_all()
        self.assertEqual(o.status, 'cancelled')

    def test_orb_ticket_cannot_be_switched_to_market(self):
        import asyncio
        from server.routers import trading
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.4,
                  status='awaiting', mode='live', sim=0, source='auto', order_type='limit',
                  created_at=datetime(2026, 12, 15, 4, 0))
        self.db.add(o); self.db.commit()

        class Req:
            async def json(self):
                return {'market': True}
        r = asyncio.run(trading.update_entry(o.id, Req(), user=self.u, db=self.db))
        self.assertEqual(r.status_code, 400)
        self.assertIn('never sent at the market', r.body.decode())
        self.db.expire_all()
        self.assertEqual((o.order_type, o.entry), ('limit', 100.5))



class ReplaceOnlyWhenTheSignalChanged(OrderEngineRound2):
    """Review round 3 (R2-A / R2-B): an owner's edit is never 'replaced' by the unchanged signal on the next pass."""

    def _edit(self, **vals):
        o = self.db.query(Order).one()
        for k, v in vals.items():
            setattr(o, k, v)
        self.db.commit()
        return o

    def test_r2a_semi_ticket_with_an_edited_stop_is_kept(self):
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place()
            o = self._edit(stop=99.8, note=self.db.query(Order).one().note + ' [EDITED]')
            self.assertEqual(self._place(), 0)
        self.db.expire_all()
        self.assertEqual([(x.status, x.stop) for x in self.db.query(Order).all()], [('awaiting', 99.8)])

    def test_r2b_working_paper_limit_with_a_moved_stop_is_kept(self):
        self._place()
        self._edit(stop=99.8)                       # /orders/{id}/stop: no marker, but the row differs from its signal
        self.assertEqual(self._place(), 0)
        self.db.expire_all()
        self.assertEqual([(x.status, x.stop) for x in self.db.query(Order).all()], [('pending', 99.8)])

    def test_r2b_live_working_limit_with_a_moved_entry_is_never_cancelled(self):
        self._place()
        o = self._edit(entry=100.4, mode='live', broker_order_id='B1')
        with patch.object(oe, '_book', return_value=('live', 0)), patch.object(oe, '_cancel_orb_limit_live') as c:
            self.assertEqual(self._place(stop=99.0), 0)                  # even a changed signal: the owner's row stays
        c.assert_not_called()
        self.db.expire_all()
        self.assertEqual(o.status, 'pending')

    def test_a_refused_new_ticket_leaves_the_old_one_working(self):
        self._place(stop=99.0)
        with patch.object(oe, '_cap_qty', return_value=0):               # the new ticket fails a later gate (size)
            self.assertEqual(self._place(stop=99.4), 0)
        self.db.expire_all()
        self.assertEqual([(x.status, x.stop) for x in self.db.query(Order).all()], [('pending', 99.0)])

    def test_rows_without_a_signal_tag_are_never_replaced(self):
        self._place(stop=99.0)
        self._edit(note='Auto trade — algo RETEST_READY.')
        self.assertEqual(self._place(stop=99.4), 0)
        self.assertEqual(self.db.query(Order).count(), 1)


class CancelRateAndUnreadableRadar(OrderEngineRound2):
    def test_global_cap_on_broker_cancels(self):
        rows = []
        for i in range(8):
            o = Order(user_id=self.u.id, symbol=f'NSE:S{i}-EQ', side='LONG', qty=10, entry=100.5, stop=99.4,
                      status='pending', mode='live', sim=0, source='auto', order_type='limit', broker_order_id=f'B{i}',
                      created_at=datetime(2026, 12, 15, 4, 0))
            self.db.add(o); rows.append(o)
        self.db.commit()
        self.rows = []
        self.rows = [dict(self.ROW, symbol=f'NSE:S{i}-EQ', state='EXPIRED', entry=None, stop=None) for i in range(8)]
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(oe, '_cancel_live_entry') as c:
            self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), oe._ORB_CANCEL_MAX)
        self.assertEqual(c.call_count, oe._ORB_CANCEL_MAX)

    def test_one_alert_when_the_radar_stays_unreadable(self):
        self._place()
        self.rows = []
        t = [1000.0]
        with patch.object(oe, '_mono', side_effect=lambda: t[0]), patch.object(oe, '_alert') as al:
            oe._withdraw_orb_limits(self.db, OCFG)
            t[0] += 300; oe._withdraw_orb_limits(self.db, OCFG)
            al.assert_not_called()
            t[0] += 301; oe._withdraw_orb_limits(self.db, OCFG)
        al.assert_called_once()
        self.assertEqual(self.db.query(Order).one().status, 'pending')     # still working, by design



class ConfirmVersusReplaceRace(OrderEngineRound2):
    """Review round 4 (R3-A): the owner's Confirm and the engine's replacement can never both win."""

    def _semi_ticket(self, mode='paper'):
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place(stop=99.4)
        o = self.db.query(Order).one()
        if mode == 'live':
            o.mode = 'live'; self.db.commit()
        return o

    def _race(self, old, mode):
        real = oe._place_auto_order

        def racing(*a, **k):
            # the owner's Confirm (another request) claims the old ticket while this pass is placing the new one
            self.db.query(Order).filter(Order.id == old.id).update({'status': 'pending'}, synchronize_session=False)
            self.db.commit()
            return real(*a, **k)
        ctx = [patch.object(oe, '_exec_mode', return_value='semi'), patch.object(oe, '_place_auto_order', side_effect=racing)]
        if mode == 'live':
            ctx.append(patch.object(oe, '_book', return_value=('live', 0)))
        for c in ctx:
            c.start()
        try:
            self._place(stop=99.2)
        finally:
            for c in ctx:
                c.stop()
        self.db.expire_all()
        return sorted((x.id, x.status, x.stop, x.exit_reason) for x in self.db.query(Order).all())

    def _confirm_first(self, old, mode):
        # Confirm wins BEFORE the claim: the pass sees the row confirmed and leaves it alone, placing nothing
        def claim_then(*a, **k):
            self.db.query(Order).filter(Order.id == old.id).update({'status': 'pending'}, synchronize_session=False)
            self.db.commit()
            return oe._claim_orb_row.__wrapped__(*a, **k) if hasattr(oe._claim_orb_row, '__wrapped__') else real(*a, **k)
        real = oe._claim_orb_row
        with patch.object(oe, '_exec_mode', return_value='semi'), patch.object(oe, '_claim_orb_row', side_effect=claim_then):
            self._place(stop=99.2)
        self.db.expire_all()
        return sorted((x.id, x.status, x.stop) for x in self.db.query(Order).all())

    def test_r3a_paper_confirm_before_the_claim_keeps_the_confirmed_row_only(self):
        old = self._semi_ticket()
        self.assertEqual(self._confirm_first(old, 'paper'), [(old.id, 'pending', 99.4)])

    def test_r3a_live_confirm_before_the_claim_keeps_the_confirmed_row_only(self):
        old = self._semi_ticket('live')
        with patch.object(oe, '_book', return_value=('live', 0)):
            self.assertEqual(self._confirm_first(old, 'live'), [(old.id, 'pending', 99.4)])

    def test_r3a_probe_forced_status_change_during_placement_leaves_one_ticket(self):
        # the reviewer's probe: the old row is forced to 'pending' while the new ticket is being placed
        for mode in ('paper', 'live'):
            self.db.query(Order).delete(); self.db.commit()
            old = self._semi_ticket(mode)
            rows = self._race(old, mode)
            live = [r for r in rows if r[1] in ('pending', 'awaiting')]
            self.assertEqual(live, [(old.id, 'pending', 99.4, 'replaced')], mode)   # one order: the confirmed one

    def test_r3a_claim_first_then_confirm_is_refused(self):
        import asyncio
        from server.routers import trading
        old = self._semi_ticket()
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place(stop=99.2)                                       # the signal changed: replaced
        self.db.expire_all()
        self.assertEqual((old.status, old.exit_reason), ('cancelled', 'replaced'))
        r = asyncio.run(trading.confirm_order(old.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('replaced by a newer ticket', r.body.decode())
        self.assertEqual(sorted(x.status for x in self.db.query(Order).all()), ['awaiting', 'cancelled'])

    def test_confirm_losing_the_claim_to_a_replacement_says_so(self):
        import asyncio
        from server.routers import trading
        old = self._semi_ticket()
        self.rows = [dict(self.ROW, stop=99.4)]
        real = oe._account_gate

        def replaced_meanwhile(*a, **k):        # the engine claims it after Confirm's first checks, before its own claim
            oe._claim_orb_row(self.db, old, 'awaiting')
            return real(*a, **k)
        with patch.object(oe, '_account_gate', side_effect=replaced_meanwhile):
            r = asyncio.run(trading.confirm_order(old.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('just replaced by a newer ticket', r.body.decode())

    def test_failed_placement_puts_the_old_ticket_back(self):
        old = self._semi_ticket()
        with patch.object(oe, '_exec_mode', return_value='semi'), patch.object(oe, '_place_auto_order', return_value=None):
            self._place(stop=99.2)
        self.db.expire_all()
        self.assertEqual((old.status, old.exit_reason, old.stop), ('awaiting', None, 99.4))
        self.assertNotIn('replaced', old.note)

    def test_live_cancel_only_after_the_margin_gate(self):
        self._place(stop=99.0)
        o = self.db.query(Order).one(); o.mode = 'live'; o.broker_order_id = 'B1'; self.db.commit()
        with patch.object(oe, '_book', return_value=('live', 0)), \
                patch.object(oe, '_parity_ctx', return_value=('A', 'T', 0.0, set())), \
                patch.object(oe, '_gate_entry', return_value=None), \
                patch.object(oe, '_cancel_orb_limit_live') as c:
            self._place(stop=99.4)                                       # refused at the margin gate
        c.assert_not_called()

    def test_unreadable_alert_rearms_after_the_radar_comes_back(self):
        self._place()
        t = [1000.0]
        with patch.object(oe, '_mono', side_effect=lambda: t[0]), patch.object(oe, '_alert', side_effect=lambda db, u, o, k, txt: oe._ALERTED.add((o.id, k)) or sent.append(k)):
            sent = []
            self.rows = []; oe._withdraw_orb_limits(self.db, OCFG); t[0] += 700; oe._withdraw_orb_limits(self.db, OCFG)
            self.rows = [dict(self.ROW)]; oe._withdraw_orb_limits(self.db, OCFG)                 # readable again
            self.rows = []; t[0] += 10; oe._withdraw_orb_limits(self.db, OCFG); t[0] += 700; oe._withdraw_orb_limits(self.db, OCFG)
        self.assertEqual(len(sent), 2)
        for k in [k for k in oe._ALERTED if k[1] == 'orb_limit_unverified']:
            oe._ALERTED.discard(k)


if __name__ == '__main__':
    unittest.main()
