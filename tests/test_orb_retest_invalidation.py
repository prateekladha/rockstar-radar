"""ORB audit fixes, driven through the engine's real ingest path (never by calling the helpers directly).

O-A4  A RETEST_READY must be withdrawn when a later CLOSED bar runs more than `retest_runaway_pct` past the
      entry (EXPIRED) or closes back through the stop (RETRACTED) - on the authoritative-only feed (backtest,
      simulation, resume) and on the live feed (provisional bars + official copies).
      Provisional rule: a live (provisional) bar never invalidates by itself; it asks REST for the official
      copy of that bar (`pending_reconcile`), and the official copy decides - exactly once. While the retest
      ITSELF is provisional, later bars are held and judged only once its official copy settles the ticket.
O-B1  One STRICT R:R comparison (tradeability exactly as before: rr >= min, no tolerance); a failed ratio is
      printed floored, so "net R:R 0.50 < 0.5" cannot occur (real case: IDFCFIRSTB 2026-11-27).
O-A2  A target the level engine made up (no real level ahead) is labelled as such: truthful reason text and
      a `target_synthetic` flag on the plan and on the radar row. Tradeability is unchanged.
"""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import date, datetime, timedelta

from radar import levels as level_engine
from radar.engine import RadarEngine
from radar.models import Candle, Instrument, Tick
from radar.rvol import synthetic_baseline
from radar.utils import IST, load_config

D = date(2026, 12, 9)
OR = (100, 100.5, 99.5, 100.2, 50000)
BRK = (100.2, 100.9, 100.1, 100.8, 400000)        # closes 0.3% above ORH 100.5 on heavy volume
RETEST = (100.8, 100.9, 100.55, 100.7, 50000)     # entry 100.7
RUNAWAY = (100.7, 103.0, 100.7, 103.0, 50000)     # +2.3% past the entry (limit 0.6%)
COLLAPSE = (100.7, 100.7, 98.0, 98.0, 50000)      # closes far below the stop
QUIET = (100.7, 100.9, 100.6, 100.8, 50000)       # neither


def T(h, m):
    return datetime(2026, 12, 9, h, m, tzinfo=IST)


def slots():
    out, t = {}, T(9, 15)
    while t < T(15, 30):
        out[t.strftime('%H:%M')] = 10000
        t += timedelta(minutes=5)
    return out


def mk(over=None, res=(104.0,), sup=(96.0,), mode='BACKTEST'):
    # orb_true_retest / orb_entry_limit_at_level pinned to the LEGACY rule (a bar within the tolerance, entry at its
    # close): these cases test the invalidation / reconciliation MECHANICS, several of them on an entry that differs
    # between a live and an official copy - which a limit at the OR edge never does. The 2026-12-19 rule (a true
    # retest, a limit at the edge) is covered, with the same mechanics, in tests/test_orb_true_retest.py.
    cfg = dict(load_config(), orb_rvol_mode='per_bar', min_net_reward_risk=0.5, use_one_minute_candles=False, use_level_engine=False,
               orb_stop_beyond_liquidity=False, retest_runaway_pct=0.6, retest_reversal_invalidate=True,
               orb_true_retest=False, orb_entry_limit_at_level=False,
               # the stop these exact figures were built on: before 2026-12-19 'structure' also took the ATR floor,
               # i.e. it was identical to 'atr_floor' (audit O-A5)
               orb_stop_mode='atr_floor')
    cfg.update(over or {})
    ins = Instrument('X', daily_atr_pct=2.0, median_turnover_cr=100, previous_close=100,
                     resistance=list(res), support=list(sup), previous_high=101.5, previous_low=98.5)
    e = RadarEngine([ins], cfg, D, mode=mode)
    e.set_baseline('X', synthetic_baseline(slots()))
    return e


def feed(e, bars, prov=False, start=(9, 15), tick=False):
    t = T(*start)
    for o, h, l, c, v in bars:
        obs = t + timedelta(minutes=5, seconds=5)
        if tick:
            e.states['X'].last_tick = Tick('X', c, obs - timedelta(seconds=2))
        e.ingest_closed_bar('X', Candle(t, o, h, l, c, v), observed_at=obs, provisional=prov)
        t += timedelta(minutes=5)


def states(e):
    return [ev.state for ev in e.events]


class AuthoritativeFeed(unittest.TestCase):
    """Backtest / simulation / resume: every bar arrives once, official."""

    def test_runaway_bar_expires_the_retest(self):
        e = mk()
        feed(e, [OR, BRK, RETEST])
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')
        feed(e, [RUNAWAY], start=(9, 30))
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIn('ran', st.reason)
        self.assertIsNone(st.entry)
        self.assertEqual(states(e).count('EXPIRED'), 1)

    def test_close_through_the_stop_retracts_the_retest(self):
        e = mk()
        feed(e, [OR, BRK, RETEST, COLLAPSE])
        st = e.states['X']
        self.assertEqual(st.state, 'RETRACTED')
        self.assertIsNone(st.stop)
        self.assertEqual(states(e).count('RETRACTED'), 1)

    def test_a_quiet_bar_leaves_it_standing_and_a_later_one_still_invalidates(self):
        e = mk()
        feed(e, [OR, BRK, RETEST, QUIET, QUIET])
        self.assertEqual(e.states['X'].state, 'RETEST_READY')
        feed(e, [COLLAPSE], start=(9, 40))
        self.assertEqual(e.states['X'].state, 'RETRACTED')

    def test_checked_after_the_signal_window_too(self):
        # the invalidation is about a standing signal, not about new signals: it has no clock cutoff
        e = mk({'new_signals_stop': '09:35', 'retest_expiry_minutes': 5})
        feed(e, [OR, BRK, RETEST])
        feed(e, [COLLAPSE], start=(10, 30))
        self.assertEqual(e.states['X'].state, 'RETRACTED')

    def test_each_bar_is_judged_once(self):
        e = mk()
        feed(e, [OR, BRK, RETEST, RUNAWAY])
        n = len(e.events)
        feed(e, [RUNAWAY], start=(9, 30))                      # the same bar delivered again
        feed(e, [COLLAPSE], start=(9, 35))                     # a dead row is not judged again
        self.assertEqual(len(e.events), n)
        self.assertEqual(e.states['X'].state, 'EXPIRED')

    def test_switches_still_work(self):
        e = mk({'retest_runaway_pct': 0, 'retest_reversal_invalidate': False})
        feed(e, [OR, BRK, RETEST, RUNAWAY, COLLAPSE])
        self.assertEqual(e.states['X'].state, 'RETEST_READY')

    def test_short_side_mirror(self):
        e = mk(sup=(95.0,))
        feed(e, [OR, (99.8, 99.9, 99.2, 99.25, 400000), (99.25, 99.45, 99.2, 99.3, 50000)])
        st = e.states['X']
        self.assertEqual((st.state, st.side), ('RETEST_READY', 'SHORT'))
        feed(e, [(99.3, 101.5, 99.3, 101.5, 50000)], start=(9, 30))     # closes above the stop
        self.assertEqual(st.state, 'RETRACTED')
        e = mk(sup=(95.0,))
        feed(e, [OR, (99.8, 99.9, 99.2, 99.25, 400000), (99.25, 99.45, 99.2, 99.3, 50000),
                 (99.3, 99.3, 97.5, 97.5, 50000)])                       # -1.8% past the entry
        self.assertEqual(e.states['X'].state, 'EXPIRED')


class LiveFeed(unittest.TestCase):
    """Live: bars first arrive provisional (built from ticks); REST delivers the official copy later."""

    def _ready(self, mode='LIVE'):
        e = mk(mode=mode)
        feed(e, [OR], tick=True)
        feed(e, [BRK, RETEST], prov=True, start=(9, 20), tick=True)
        feed(e, [BRK, RETEST], start=(9, 20), tick=True)       # official copies validate both
        st = e.states['X']
        self.assertEqual((st.state, st.retest_provisional), ('RETEST_READY', False))
        self.assertFalse(e.pending_reconcile('X'))
        return e, st

    def test_provisional_bar_does_not_invalidate_but_asks_for_the_official_copy(self):
        for bar in (COLLAPSE, RUNAWAY):
            e, st = self._ready()
            feed(e, [bar], prov=True, start=(9, 30), tick=True)
            self.assertEqual(st.state, 'RETEST_READY')         # a live bar alone never withdraws a signal
            self.assertTrue(e.pending_reconcile('X'))          # ...but REST is asked for the official bar
            self.assertTrue(e.snapshot(T(9, 36))['all'][0]['retest_invalidation_pending'])

    def test_official_copy_then_invalidates(self):
        for bar, want in ((COLLAPSE, 'RETRACTED'), (RUNAWAY, 'EXPIRED')):
            e, st = self._ready()
            feed(e, [bar], prov=True, start=(9, 30), tick=True)
            feed(e, [bar], start=(9, 30), tick=True)
            self.assertEqual(st.state, want)
            self.assertEqual(states(e).count(want), 1)
            self.assertFalse(e.pending_reconcile('X'))

    def test_official_copy_that_disagrees_leaves_the_signal_and_stops_the_refetch(self):
        e, st = self._ready()
        feed(e, [COLLAPSE], prov=True, start=(9, 30), tick=True)
        feed(e, [QUIET], start=(9, 30), tick=True)             # the official bar never closed through the stop
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(e.pending_reconcile('X'))
        self.assertFalse(e.snapshot(T(9, 36))['all'][0]['retest_invalidation_pending'])

    def test_quiet_provisional_bar_costs_no_rest_request(self):
        e, st = self._ready()
        feed(e, [QUIET], prov=True, start=(9, 30), tick=True)
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(e.pending_reconcile('X'))

    def test_official_bar_seen_first_invalidates_directly(self):
        e, st = self._ready()
        feed(e, [COLLAPSE], start=(9, 30), tick=True)          # no live copy: REST delivered it first
        self.assertEqual(st.state, 'RETRACTED')

    def test_late_official_copy_of_an_older_bar_says_nothing(self):
        # an official copy of a bar from BEFORE the retest must not invalidate it, however it closed
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK, (100.8, 101.2, 100.85, 101.0, 50000), RETEST], prov=True, start=(9, 20), tick=True)
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertEqual(st.retest_bar_ts, int(T(9, 30).timestamp()))
        e.states['X'].last_tick = Tick('X', 100.7, T(9, 36))
        e.ingest_closed_bar('X', Candle(T(9, 25), 100.8, 103.0, 100.6, 103.0, 50000), observed_at=T(9, 36),
                            provisional=False)
        self.assertEqual(st.state, 'RETEST_READY')


def ing(e, bar, h, m, prov, wall=None, tick_at=None):
    st = e.states['X']
    if tick_at is not None:
        st.last_tick = Tick('X', bar[3], tick_at)
    e.ingest_closed_bar('X', Candle(T(h, m), *bar), observed_at=wall or (T(h, m) + timedelta(minutes=5, seconds=5)),
                        provisional=prov)


class ProvisionalRetestIsNotJudgedOnItsLiveLevels(unittest.TestCase):
    """While the retest itself is provisional (its official copy not yet in), later bars are NOT judged
    against its live levels: they are held, and judged in order once the retest's official copy settles it."""
    OFFICIAL_R = (100.8, 101.0, 100.55, 100.95, 50000)     # the official retest closes 100.95 (live: 100.70)
    NEXT = (100.95, 101.4, 100.9, 101.35, 50000)           # 0.645% past 100.70, but only 0.40% past 100.95

    def _live_retest(self):
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        ing(e, BRK, 9, 20, True, tick_at=T(9, 25)); ing(e, BRK, 9, 20, False, tick_at=T(9, 25) + timedelta(seconds=10))
        ing(e, RETEST, 9, 25, True, tick_at=T(9, 30))
        st = e.states['X']
        self.assertEqual((st.state, st.retest_provisional, st.entry), ('RETEST_READY', True, 100.7))
        return e, st

    def test_runaway_judged_against_the_official_retest_not_the_live_one(self):   # review orb_s1b
        w = T(9, 35) + timedelta(seconds=20)
        e, st = self._live_retest()
        st.last_tick = Tick('X', 100.7, T(9, 30) + timedelta(seconds=1))      # then the feed goes quiet
        ing(e, self.OFFICIAL_R, 9, 25, False, wall=w)                         # stale: deferred
        ing(e, self.NEXT, 9, 30, False, wall=w)                               # first seen official: held
        self.assertEqual(st.state, 'RETEST_READY')
        st.last_tick = Tick('X', 101.3, T(9, 41))
        ing(e, self.OFFICIAL_R, 9, 25, False, wall=T(9, 41) + timedelta(seconds=1))
        self.assertEqual((st.state, st.entry, st.retest_provisional), ('RETEST_READY', 100.95, False))
        self.assertEqual(states(e), ['CONFIRMED', 'RETEST_READY'])

    def test_a_held_runaway_bar_still_expires_it_after_validation(self):
        e, st = self._live_retest()
        ing(e, RUNAWAY, 9, 30, False, tick_at=T(9, 35))          # official, first seen, retest still provisional
        self.assertEqual(st.state, 'RETEST_READY')
        ing(e, RETEST, 9, 25, False, tick_at=T(9, 35) + timedelta(seconds=10))   # validates entry 100.70
        self.assertEqual(st.state, 'EXPIRED')
        self.assertEqual(states(e), ['CONFIRMED', 'RETEST_READY', 'EXPIRED'])

    def test_review_s1_close_through_the_live_stop_waits_for_the_official_retest(self):
        e, st = self._live_retest()
        st.last_tick = Tick('X', 100.7, T(9, 30) + timedelta(seconds=10))
        e.ingest_closed_bar('X', Candle(T(9, 25), *RETEST), observed_at=T(9, 35) + timedelta(seconds=20),
                            provisional=False)                                 # stale: deferred
        e.ingest_closed_bar('X', Candle(T(9, 30), *COLLAPSE), observed_at=T(9, 35) + timedelta(seconds=20),
                            provisional=False)
        self.assertEqual((st.state, st.retest_provisional), ('RETEST_READY', True))   # held, not judged
        st.last_tick = Tick('X', 98, T(9, 41))
        e.ingest_closed_bar('X', Candle(T(9, 25), *RETEST), observed_at=T(9, 41), provisional=False)
        self.assertEqual(st.state, 'RETRACTED')                                # judged once R settled
        self.assertEqual(states(e), ['CONFIRMED', 'RETEST_READY', 'RETRACTED'])

    def test_held_bars_dropped_when_the_official_copy_withdraws_the_retest(self):
        e, st = self._live_retest()
        ing(e, COLLAPSE, 9, 30, False, tick_at=T(9, 35))
        ing(e, (100.8, 101.3, 100.85, 101.2, 50000), 9, 25, False, tick_at=T(9, 35) + timedelta(seconds=5))
        self.assertEqual((st.state, st.retest_withdrawn), ('CONFIRMED', True))
        self.assertNotIn('RETRACTED', states(e))


class StaleInvalidationFlags(unittest.TestCase):
    def test_review_s2_a_withdrawn_retests_flag_does_not_leak_to_the_next_retest(self):
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK, RETEST], prov=True, start=(9, 20), tick=True)
        feed(e, [BRK], start=(9, 20), tick=True)
        feed(e, [COLLAPSE], prov=True, start=(9, 30), tick=True)        # live bar after a provisional retest
        st = e.states['X']
        feed(e, [(100.8, 101.3, 100.85, 101.2, 50000)], start=(9, 25), tick=True)   # official R: not a retest
        self.assertEqual((st.state, st.retest_withdrawn), ('CONFIRMED', True))
        self.assertEqual(st.invalidation_ts, set())
        feed(e, [RETEST], prov=True, start=(9, 35), tick=True)
        feed(e, [RETEST], start=(9, 35), tick=True)                      # a new real retest at 9:35
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(e.pending_reconcile('X'))
        self.assertFalse(e.snapshot(T(9, 41))['all'][0]['retest_invalidation_pending'])

    def test_flags_from_before_the_retest_bar_are_ignored(self):
        e = mk(mode='LIVE')
        feed(e, [OR], tick=True)
        feed(e, [BRK, RETEST], prov=True, start=(9, 20), tick=True)
        feed(e, [BRK, RETEST], start=(9, 20), tick=True)
        st = e.states['X']
        st.invalidation_ts.add(int(T(9, 20).timestamp()))              # a stale entry for an older bar
        st.provisional_ts.add(int(T(9, 20).timestamp()))
        self.assertFalse(e.pending_reconcile('X'))
        self.assertFalse(e.snapshot(T(9, 31))['all'][0]['retest_invalidation_pending'])


class InvalidationIsMarkedOnTheRow(unittest.TestCase):
    def test_row_says_an_invalidation_withdrew_it(self):
        e = mk()
        feed(e, [OR, BRK, RETEST, COLLAPSE])
        self.assertIs(e.snapshot(T(9, 36))['all'][0]['retest_invalidated'], True)
        e = mk()
        feed(e, [OR, BRK, RETEST])
        self.assertIs(e.snapshot(T(9, 31))['all'][0]['retest_invalidated'], False)


class OneRewardRiskComparison(unittest.TestCase):
    def test_gate_helper_is_shared(self):
        self.assertFalse(level_engine.rr_meets(0.5 - 1e-9, 0.5))
        self.assertTrue(level_engine.rr_meets(0.5, 0.5))
        self.assertFalse(level_engine.rr_meets(0.49, 0.5))
        self.assertFalse(level_engine.rr_meets(None, 0.5))

    def test_a_failed_ratio_never_prints_as_meeting_the_minimum(self):
        # shipped numbers: 0.497 against a minimum of 0.5 used to print "net R:R 0.50 < 0.5"
        self.assertEqual(RadarEngine._rr_below(0.497, 0.5), '0.49')
        self.assertEqual(RadarEngine._rr_below(0.31, 0.5), '0.31')
        e = mk({'min_net_reward_risk': 0.5}, res=(101.426,))     # a real target a hair short of the minimum
        feed(e, [OR, BRK, RETEST])
        st = e.states['X']
        self.assertEqual(st.state, 'RISK_FAIL')
        self.assertNotIn('0.50 <', st.reason)
        self.assertRegex(st.reason, r'net R:R 0\.4\d+\b')   # wording changed 2026-12-19; still floored

    def test_gate_is_strict_as_before(self):
        # the owner has not approved any change to tradeability: tradeable iff rr >= min, no tolerance
        self.assertFalse(level_engine.rr_meets(0.49999999999999406, 0.5))
        self.assertTrue(level_engine.rr_meets(0.5, 0.5))

    def _with_plan_rr(self, rr):
        """A retest whose Level Engine plan comes back with net R:R `rr` (the real IDFCFIRSTB 2026-11-27 case:
        a target built to meet 0.5 exactly, recomputed as 0.49999999999999406)."""
        plan = level_engine.TradePlan(direction='LONG', entry=100.7, stop=100.0, targets=[101.05], qty=0, rr=rr,
                                      score=None, target_synthetic=True)
        e = mk({'use_level_engine': True, 'min_net_reward_risk': 0.5})
        with patch.object(RadarEngine, '_level_plan', return_value=plan):
            feed(e, [OR, BRK, RETEST])
        return e.states['X']

    def test_idfcfirstb_hair_under_the_minimum_stays_risk_fail_and_says_so(self):
        st = self._with_plan_rr(0.49999999999999406)
        self.assertEqual(st.state, 'RISK_FAIL')                    # as on the base commit
        self.assertIn('0.49', st.reason)
        self.assertNotIn('0.50', st.reason)
        st = self._with_plan_rr(0.5)
        self.assertEqual(st.state, 'RETEST_READY')

    def test_a_failed_ratio_is_printed_floored(self):
        self.assertEqual(RadarEngine._rr_below(0.49999999999999406, 0.5), '0.49')
        self.assertEqual(RadarEngine._rr_below(0.29, 0.5), '0.29')       # 0.29 * 100 = 28.999... in floats
        self.assertEqual(RadarEngine._rr_below(1.99996, 2.0), '1.99')

    def test_sweep_never_prints_a_failed_ratio_at_or_above_the_minimum(self):
        import re
        seen = 0
        for i in range(300):
            px = 100.0 + i * 0.37
            k = px / 100.0
            # far-side stop ON (shipped): the Level Engine's plan is then often widened below the minimum
            # legacy target rules (a made-up target at the minimum, the far stop applied after it) - the case
            # that produced float hairs; the default rules never make a target up (test_orb_true_retest.py)
            e = mk({'use_level_engine': True, 'min_net_reward_risk': 0.5, 'orb_stop_beyond_liquidity': True,
                    'orb_struct_buffer_pct': 0.10 + (i % 7) * 0.05, 'orb_no_level_no_trade': False,
                    'orb_stop_before_target': False}, res=(), sup=())
            e.states['X'].info.previous_high = e.states['X'].info.previous_low = 0
            e.states['X'].info.previous_close = px
            feed(e, [tuple(round(x * k, 2) for x in OR[:4]) + (50000,),
                     tuple(round(x * k, 2) for x in BRK[:4]) + (400000,),
                     tuple(round(x * k, 2) for x in RETEST[:4]) + (50000,)])
            st = e.states['X']
            if st.state == 'RISK_FAIL' and st.net_rr is not None:
                seen += 1
                shown = [float(x) for x in re.findall(r'R:R (\d+\.\d+)', st.reason)]
                self.assertTrue(shown and all(v < 0.5 for v in shown), st.reason)
        self.assertGreater(seen, 0)


def _history_dir():
    for p in (os.environ.get('SMC_HISTORY_DIR'), Path(__file__).resolve().parents[1] / 'data' / 'history_5m'):
        if p and Path(p).is_dir():
            return Path(p)
    return None


@unittest.skipUnless(_history_dir(), 'no 5-minute history on disk')
class RealIdfcFirstB(unittest.TestCase):
    def test_2026_11_27_is_risk_fail_as_on_base(self):
        import csv, gzip, sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
        import backtest as smcbt
        from backtest_orb import _instrument_for, _by_day
        from radar.rvol import build_baseline
        seen, cs = set(), []
        for sub in ('older', 'recent'):
            p = _history_dir() / sub / 'NSE_IDFCFIRSTB-EQ.csv.gz'
            if not p.exists():
                continue
            with gzip.open(p, 'rt') as f:
                for r in csv.reader(f):
                    if r and r[0].isdigit() and r[0] not in seen:
                        seen.add(r[0])
                        cs.append(Candle(datetime.fromtimestamp(int(r[0]), IST), float(r[1]), float(r[2]),
                                         float(r[3]), float(r[4]), int(float(r[5]))))
        cs.sort(key=lambda c: c.at)
        d = date(2026, 11, 27)
        bd = _by_day(cs)
        if d not in bd:
            self.skipTest('IDFCFIRSTB 2026-11-27 not on disk')
        # the rules in force on the base commit (2026-12-19 owner decisions switched off): reproduces the base result
        cfg = dict(load_config(), orb_rvol_mode='per_bar', min_net_reward_risk=0.5,   # the base commit's values
                   orb_true_retest=False, orb_entry_limit_at_level=False, orb_no_level_no_trade=False,
                   orb_stop_before_target=False, orb_stop_mode='atr_floor', orb_plan_from_retest_bar=False)
        e = RadarEngine([_instrument_for('IDFCFIRSTB', bd, d, smcbt._daily_atr_pct(cs))], cfg, d, mode='REPLAY')
        e.set_baseline('IDFCFIRSTB', build_baseline(cs, cutoff=d, length=int(cfg.get('rvol_length', 20) or 20)))
        for bar in bd[d]:
            obs = bar.at + timedelta(minutes=5, seconds=1)
            e.update_tick(Tick(symbol='IDFCFIRSTB', price=bar.close, time=obs - timedelta(seconds=1)), received_at=obs)
            e.ingest_closed_bar('IDFCFIRSTB', bar, observed_at=obs)
            st = e.states['IDFCFIRSTB']
            if st.state in ('RISK_FAIL', 'RETEST_READY'):
                break
        self.assertEqual((st.state, st.net_rr), ('RISK_FAIL', 0.49999999999999406))
        self.assertNotIn('0.50 <', st.reason)


class SyntheticTargetIsLabelled(unittest.TestCase):
    # The LEGACY switch (orb_no_level_no_trade=false): the made-up target is labelled. By default there is no made-up
    # target at all - no real level, no trade (tests/test_orb_true_retest.py).
    def _run(self, **kw):
        e = mk({'use_level_engine': True, 'min_net_reward_risk': 0.5, 'orb_no_level_no_trade': False}, **kw)
        return e

    def test_no_level_ahead_reason_and_flag(self):
        e = self._run(res=(), sup=())
        e.states['X'].info.previous_high = e.states['X'].info.previous_low = 0
        feed(e, [OR, BRK, RETEST])
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')             # tradeability NOT changed (owner decision)
        self.assertTrue(st.target_synthetic)
        self.assertIn('no prior level ahead', st.reason.lower())
        self.assertNotIn('nearest prior-session target supports', st.reason)
        row = e.snapshot(T(9, 31))['all'][0]
        self.assertIs(row['target_synthetic'], True)

    def test_real_level_ahead_is_not_flagged(self):
        e = mk({'use_level_engine': False})
        feed(e, [OR, BRK, RETEST])
        st = e.states['X']
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(st.target_synthetic)
        self.assertIs(e.snapshot(T(9, 31))['all'][0]['target_synthetic'], False)

    def test_plan_carries_the_flag(self):
        z = level_engine.build_zones([level_engine.Level(price=99.0, kind='EMA', side='support', weight=1.0)], 1.0)
        plan = level_engine.price_trade('LONG', 100.0, z, atr=1.0, config={'min_net_reward_risk': 1.0,
                                                                          'orb_no_level_no_trade': False})
        self.assertTrue(plan.target_synthetic)
        z = level_engine.build_zones([level_engine.Level(price=99.0, kind='EMA', side='support', weight=1.0),
                                      level_engine.Level(price=110.0, kind='PDH', side='resistance', weight=1.0)], 1.0)
        plan = level_engine.price_trade('LONG', 100.0, z, atr=1.0, config={'min_net_reward_risk': 1.0})
        self.assertFalse(plan.target_synthetic)
        self.assertEqual(plan.targets[0], 110.0)


if __name__ == '__main__':
    unittest.main()
