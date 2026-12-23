"""Realtime provisional confirmation + authoritative reconciliation (Phase 1 wiring)."""
import unittest
from datetime import date, timedelta

from radar.aggregator import LiveCandleBuilder
from radar.engine import RadarEngine
from radar.models import Candle, Instrument, Tick
from radar.utils import load_config, market_dt

DAY = date(2026, 11, 5)
SYM = 'NSE:BHARTIARTL-EQ'
# Written against 5-minute bars; see test_one_minute_candles.py for the 1-minute path.
# use_level_engine OFF: these test the formula / provisional-reconcile path (Level Engine default ON
# in prod is covered by tests/test_levels.py + tests/test_level_wiring.py).
CFG = dict(load_config(), use_one_minute_candles=False, rvol_mode='per_bar', orb_rvol_mode='per_bar', use_level_engine=False,
           orb_stop_beyond_liquidity=False,
           min_net_reward_risk=2.0,       # these tests were written for a 2:1 gate (the shipped default is lower)
           # fixtures use a breakout bar at 2.0x normal volume: keep the gate these tests were written for
           rvol_thresholds={'per_bar': {'watch': 1.0, 'ready': 1.25, 'confirm': 1.5},
                            'cumulative': {'watch': 1.0, 'ready': 1.1, 'confirm': 1.2}})


def c(hhmm, o, h, l, cl, v):
    return Candle(market_dt(DAY, hhmm), o, h, l, cl, v)


def base_engine(mode='LIVE'):
    """Engine with an authoritative opening range, baseline and a non-breakout prev bar."""
    cfg = CFG
    inst = Instrument(SYM, 'Telecom', median_turnover_cr=150, daily_atr_pct=1.5,
                      previous_close=101, resistance=[105.0], support=[95.0])
    e = RadarEngine([inst], cfg, DAY, mode=mode)
    e.ingest_closed_bar(SYM, c('09:15', 100, 101, 99.5, 100.5, 20000),
                        observed_at=market_dt(DAY, '09:20'))          # OR: ORH=101, width 1.5%
    e.set_baseline(SYM, {k: 10000 for k in ('09:15', '09:20', '09:25', '09:30', '09:35')})
    e.ingest_closed_bar(SYM, c('09:20', 100.5, 100.9, 100.1, 100.7, 12000),
                        observed_at=market_dt(DAY, '09:25'))          # prev bar, no breakout
    return e


def set_fresh_tick(e, when, price=101.3):
    e.states[SYM].last_tick = Tick(SYM, price, when - timedelta(seconds=5))


# A clean LONG breakout bar at 09:25: close 101.3 > ORH 101, small extension (0.30%),
# volume 30000 -> RVOL 3.0 and turnover ~0.30cr, close above the candle VWAP proxy.
CONFIRM_BAR = c('09:25', 100.8, 101.4, 100.7, 101.3, 30000)
CONFIRM_OBS = market_dt(DAY, '09:30') + timedelta(seconds=5)


class RealtimeTests(unittest.TestCase):
    def test_live_bar_fires_provisional_confirmation(self):
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertTrue(st.confirm_provisional)
        self.assertIn(int(market_dt(DAY, '09:25').timestamp()), st.provisional_ts)
        self.assertEqual(len(e.events), 1)
        self.assertTrue(e.events[0].provisional)
        self.assertIn('PROVISIONAL', e.events[0].note)

    def test_authoritative_bar_validates_provisional_confirmation(self):
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        # Same bar now arrives authoritatively from REST history -> validate.
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_closed_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS, provisional=False)
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertFalse(st.confirm_provisional)                  # upgraded to authoritative
        self.assertNotIn(int(market_dt(DAY, '09:25').timestamp()), st.provisional_ts)
        self.assertFalse(any(ev.state == 'RETRACTED' for ev in e.events))

    def test_confirmed_breakout_ticket_repriced_on_authoritative_validation(self):
        # The breakout ticket (what lets trigger=CONFIRMED enter on the breakout) is attached on the
        # provisional confirmation AND re-priced when the authoritative bar validates it, so a live
        # trigger=CONFIRMED entry is always sized off real (non-provisional) data.
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        st = e.states[SYM]
        self.assertEqual(st.entry, 101.0)                 # ticket present: a LIMIT at the OR edge (was the close 101.3)
        self.assertEqual(st.target, 105.0)
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_closed_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS, provisional=False)
        self.assertFalse(st.confirm_provisional)
        self.assertEqual(st.entry, 101.0)                 # still priced after authoritative validation
        self.assertEqual(st.target, 105.0)
        self.assertGreater(st.net_rr, 2)

    def test_authoritative_bar_retracts_false_provisional_confirmation(self):
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        self.assertEqual(e.states[SYM].state, 'CONFIRMED')
        # Authoritative truth: the bar actually closed BELOW ORH (no breakout) -> retract.
        truth = c('09:25', 100.8, 101.0, 100.6, 100.9, 30000)
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_closed_bar(SYM, truth, observed_at=CONFIRM_OBS, provisional=False)
        st = e.states[SYM]
        self.assertEqual(st.state, 'RETRACTED')
        self.assertIsNone(st.confirmed_at)
        self.assertFalse(st.confirm_provisional)
        self.assertTrue(any(ev.state == 'RETRACTED' for ev in e.events))

    def test_opening_range_never_anchored_from_provisional_bar(self):
        cfg = CFG
        inst = Instrument(SYM, 'Telecom', 150, 1.5, 101)
        e = RadarEngine([inst], cfg, DAY, mode='LIVE')
        e.ingest_live_bar(SYM, c('09:15', 100, 102, 99, 101, 20000),
                          observed_at=market_dt(DAY, '09:20'))
        self.assertIsNone(e.states[SYM].opening)                  # OR must be authoritative

    def test_provisional_bar_does_not_overwrite_authoritative(self):
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_closed_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS, provisional=False)
        self.assertFalse(e.states[SYM].confirm_provisional)
        n_events = len(e.events)
        # A late provisional copy of an already-authoritative bar must be ignored.
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        self.assertFalse(e.states[SYM].confirm_provisional)
        self.assertEqual(len(e.events), n_events)

    def test_provisional_retest_fires_then_authoritative_validates(self):
        e = base_engine()
        set_fresh_tick(e, CONFIRM_OBS)
        e.ingest_live_bar(SYM, CONFIRM_BAR, observed_at=CONFIRM_OBS)
        retest = c('09:30', 101.2, 101.5, 100.9, 101.2, 16000)    # pulls back to ORH, holds
        retest_obs = market_dt(DAY, '09:35') + timedelta(seconds=5)
        set_fresh_tick(e, retest_obs, price=101.2)
        e.ingest_live_bar(SYM, retest, observed_at=retest_obs)
        st = e.states[SYM]
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertTrue(st.retest_provisional)
        self.assertIsNotNone(st.entry)
        # Authoritative retest bar reconciles -> stays RETEST_READY, no longer provisional.
        set_fresh_tick(e, retest_obs, price=101.2)
        e.ingest_closed_bar(SYM, retest, observed_at=retest_obs, provisional=False)
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(st.retest_provisional)

    def test_aggregator_to_engine_end_to_end(self):
        # SIMULATION mode decouples the engine from wall-clock staleness checks so we can
        # drive the full tick -> LiveCandleBuilder -> ingest_live_bar -> signal chain.
        e = base_engine(mode='SIMULATION')
        # Observe each completed bar just after its close (as the live flush loop does
        # during market hours), instead of depending on the real wall clock.
        builder = LiveCandleBuilder(on_bar=lambda s, cd: e.ingest_live_bar(
            s, cd, observed_at=cd.at + timedelta(minutes=5, seconds=5)))
        builder.seed_prev_cumulative(SYM, 100000)                 # authoritative volume baseline
        def tick(hhmm, secs, price, cum):
            builder.add_tick(Tick(SYM, price, market_dt(DAY, hhmm) + timedelta(seconds=secs),
                                  daily_volume=cum))
        tick('09:25', 1, 100.8, 100000)      # open of the breakout bar
        tick('09:25', 120, 101.4, 118000)    # high
        tick('09:25', 299, 101.3, 130000)    # close -> bar volume 30000
        self.assertEqual(e.states[SYM].state, 'NO_SETUP')         # bar not closed yet
        tick('09:30', 2, 101.3, 131000)      # next-bar tick rolls 09:25 over -> provisional confirm
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertTrue(st.confirm_provisional)


if __name__ == '__main__':
    unittest.main()


class LateReconcileTests(unittest.TestCase):
    """REST history can lag the live stream by minutes or hours (BEL, 2026-12-11: bars from 09:25 on were
    still provisional when the breakout confirmed at 11:35). When the authoritative copies then arrive,
    bars from BEFORE the breakout must not be read as its retest, and must not disturb a real one."""
    WEAK = c('09:25', 100.8, 101.2, 100.9, 101.1, 9000)        # touches ORH and closes above it on thin volume
    BACK = c('09:30', 101.1, 101.15, 100.8, 100.9, 9000)       # falls back inside the range
    BREAK = c('09:35', 100.9, 101.5, 100.9, 101.4, 30000)      # the breakout bar
    RETEST = c('09:40', 101.4, 101.45, 101.0, 101.2, 12000)    # dips to ORH and closes above it

    def _live(self, e, bar, price):
        obs = bar.at + timedelta(minutes=5, seconds=5)
        set_fresh_tick(e, obs, price=price)
        e.ingest_live_bar(SYM, bar, observed_at=obs)
        return obs

    def _late(self, e, bars, obs, price):
        late = obs + timedelta(seconds=10)
        for bar in bars:                                       # authoritative copies, arriving late, in order
            set_fresh_tick(e, late, price=price)
            e.ingest_closed_bar(SYM, bar, observed_at=late, provisional=False)

    def _confirmed_on_live_bars(self):
        e = base_engine()
        self._live(e, self.WEAK, 101.1); self._live(e, self.BACK, 100.9)
        self.assertNotEqual(e.states[SYM].state, 'CONFIRMED')
        obs = self._live(e, self.BREAK, 101.4)
        self.assertEqual(e.states[SYM].state, 'CONFIRMED')
        return e, obs

    def test_a_bar_from_before_the_breakout_is_not_its_retest(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        self.assertEqual(st.state, 'CONFIRMED')                                     # still waiting for a retest
        self.assertFalse(st.confirm_provisional)
        self.assertFalse([ev.state for ev in e.events if ev.state in ('RETEST_READY', 'RISK_FAIL', 'FAILED')])
        self.assertEqual(st.last_signal_time, market_dt(DAY, '09:40'))              # the breakout's own time

    def test_late_validation_of_the_breakout_bar_keeps_a_real_retest_ticket(self):
        e, _ = self._confirmed_on_live_bars()
        obs = self._live(e, self.RETEST, 101.2)
        st = e.states[SYM]
        self.assertEqual(st.state, 'RETEST_READY')
        ticket = (st.entry, st.stop, st.target)
        self.assertTrue(all(ticket))
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.2)               # incl. the breakout bar
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertFalse(st.confirm_provisional)
        self.assertEqual((st.entry, st.stop, st.target), ticket)                    # the retest ticket survives

    def test_late_old_bars_leave_rvol_and_reason_alone(self):
        e, obs = self._confirmed_on_live_bars()
        st = e.states[SYM]
        rvol = st.rvol
        self._late(e, [self.WEAK, self.BACK], obs, 101.4)                           # thin old bars, late
        self.assertEqual(st.rvol, rvol)                                             # still the breakout bar's
        obs = self._live(e, self.RETEST, 101.2)
        reason = st.reason
        self._late(e, [self.BREAK], obs, 101.2)                                     # breakout validated late
        self.assertEqual((st.state, st.reason), ('RETEST_READY', reason))

    def test_an_overturned_provisional_retest_is_withdrawn_and_a_real_one_is_still_announced(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        obs = self._live(e, self.RETEST, 101.2)
        self.assertEqual(st.state, 'RETEST_READY')
        truth = c('09:40', 101.4, 101.6, 101.3, 101.5, 12000)                       # really never came back to ORH
        self._late(e, [truth], obs, 101.5)
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual((st.entry, st.stop, st.target), (None, None, None))        # nothing on offer
        self.assertEqual(st.last_signal_time, market_dt(DAY, '09:40'))              # clock back at the breakout
        self.assertEqual([ev.state for ev in e.events], ['CONFIRMED', 'RETEST_READY', 'RETEST_WITHDRAWN'])
        real = c('09:45', 101.5, 101.55, 101.0, 101.25, 12000)                      # now a genuine retest
        self._live(e, real, 101.25)
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertEqual(e.events[-1].state, 'RETEST_READY')                        # announced, not swallowed
        self.assertEqual(st.last_signal_time, market_dt(DAY, '09:50'))
        self.assertTrue(st.entry and st.stop)

    def test_a_provisional_retest_overturned_to_failed_loses_its_ticket(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        obs = self._live(e, self.RETEST, 101.2)
        self.assertEqual(st.state, 'RETEST_READY')
        truth = c('09:40', 101.4, 101.45, 100.5, 100.6, 12000)                      # really closed back inside
        self._late(e, [truth], obs, 100.6)
        self.assertEqual(st.state, 'FAILED')
        self.assertEqual((st.entry, st.stop, st.target), (None, None, None))

    def test_a_retest_first_seen_long_after_it_happened_is_not_tradeable(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        # The live stream missed the 09:40 bar; REST delivers it half an hour later.
        late = market_dt(DAY, '10:15')
        set_fresh_tick(e, late, price=101.6)
        e.ingest_closed_bar(SYM, self.RETEST, observed_at=late, provisional=False)
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIsNone(st.entry)
        self.assertIn('too late', st.reason)
        # ...whereas the same bar seen as it closes is a normal retest.
        e2, obs2 = self._confirmed_on_live_bars()
        self._late(e2, [self.WEAK, self.BACK, self.BREAK], obs2, 101.4)
        on_time = market_dt(DAY, '09:45') + timedelta(seconds=20)
        set_fresh_tick(e2, on_time, price=101.2)
        e2.ingest_closed_bar(SYM, self.RETEST, observed_at=on_time, provisional=False)
        self.assertEqual(e2.states[SYM].state, 'RETEST_READY')

    def test_slow_validation_of_a_live_retest_keeps_it(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        self._live(e, self.RETEST, 101.2)
        self.assertEqual(st.state, 'RETEST_READY')
        n = len(e.events)
        slow = market_dt(DAY, '10:30')                                              # authoritative copy 45 min later
        set_fresh_tick(e, slow, price=101.3)
        e.ingest_closed_bar(SYM, self.RETEST, observed_at=slow, provisional=False)
        self.assertEqual(st.state, 'RETEST_READY')                                  # validated, not expired
        self.assertFalse(st.retest_provisional)
        self.assertTrue(st.entry and st.stop)
        self.assertEqual(len(e.events), n)                                          # and nothing re-announced

    def test_a_late_authoritative_retest_the_live_bar_did_not_show_is_not_tradeable(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        self._live(e, c('09:40', 101.4, 101.6, 101.3, 101.5, 12000), 101.5)         # live: never came back to ORH
        self.assertEqual(st.state, 'CONFIRMED')
        slow = market_dt(DAY, '10:30')
        set_fresh_tick(e, slow, price=101.6)
        e.ingest_closed_bar(SYM, self.RETEST, observed_at=slow, provisional=False)  # official bar: it did, 45 min ago
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIsNone(st.entry)

    def test_an_ordinary_bar_after_the_breakout_changes_nothing_when_its_official_copy_arrives(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        ticket, reason, when = (st.entry, st.stop, st.target), st.reason, st.last_signal_time
        self.assertTrue(st.entry and st.stop)
        up = c('09:40', 101.4, 101.6, 101.3, 101.5, 12000)                          # keeps rising: not a retest
        obs = self._live(e, up, 101.5)
        self._late(e, [up], obs, 101.5)                                             # identical official copy
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual(((st.entry, st.stop, st.target), st.reason, st.last_signal_time), (ticket, reason, when))
        self.assertFalse(st.retest_withdrawn)
        self.assertEqual([ev.state for ev in e.events], ['CONFIRMED'])

    def test_a_live_risk_fail_overturned_to_no_retest_is_reset_without_a_signal(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        st.info.resistance = [101.6]                                                # target too close: R:R fails
        obs = self._live(e, self.RETEST, 101.2)
        self.assertEqual(st.state, 'RISK_FAIL')
        n = len(e.events)
        up = c('09:40', 101.4, 101.6, 101.3, 101.5, 12000)                          # officially: not a retest
        self._late(e, [up], obs, 101.5)
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertIsNone(st.entry)
        self.assertEqual(len(e.events), n)                                          # no "withdrawn": none was sent

    def test_a_live_risk_fail_that_a_late_official_bar_would_make_tradeable_is_expired(self):
        e, obs = self._confirmed_on_live_bars()
        # LEGACY entry rule (entry at the retest close): the scenario needs the two copies to price differently, which
        # a limit at the OR edge never does; and the stop these figures were built on ('structure' = 'atr_floor' before
        # audit O-A5). The 2026-12-19 rule's late first sighting: tests/test_orb_true_retest.py.
        e.config = dict(e.config, orb_true_retest=False, orb_entry_limit_at_level=False, orb_stop_mode='atr_floor')
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        st.info.resistance = [103.2]
        self._live(e, c('09:40', 101.4, 101.45, 101.0, 101.4, 12000), 101.4)        # live: reward too small
        self.assertEqual(st.state, 'RISK_FAIL')
        slow = market_dt(DAY, '10:30')
        set_fresh_tick(e, slow, price=101.9)
        e.ingest_closed_bar(SYM, c('09:40', 101.4, 101.45, 101.0, 101.02, 12000), observed_at=slow, provisional=False)
        self.assertEqual(st.state, 'EXPIRED')                                       # not a 45-minute-old READY
        self.assertIsNone(st.entry)

    def test_withdrawal_restores_the_breakout_score_and_a_live_failed_overturned_is_reset(self):
        e, obs = self._confirmed_on_live_bars()
        self._late(e, [self.WEAK, self.BACK, self.BREAK], obs, 101.4)
        st = e.states[SYM]
        score = st.score
        obs = self._live(e, self.RETEST, 101.2)
        self.assertEqual((st.state, st.score), ('RETEST_READY', 80))
        self._late(e, [c('09:40', 101.4, 101.6, 101.3, 101.5, 12000)], obs, 101.5)
        self.assertEqual((st.state, st.score), ('CONFIRMED', score))
        self.assertTrue(st.retest_withdrawn)
        # a live FAILED that the official bar overturns: back to waiting, clock at the breakout, de-dup re-armed
        e2, obs2 = self._confirmed_on_live_bars()
        self._late(e2, [self.WEAK, self.BACK, self.BREAK], obs2, 101.4)
        s2 = e2.states[SYM]
        obs2 = self._live(e2, c('09:40', 101.4, 101.45, 100.5, 100.6, 12000), 100.6)
        self.assertEqual(s2.state, 'FAILED')
        self._late(e2, [c('09:40', 101.4, 101.6, 101.3, 101.5, 12000)], obs2, 101.5)
        self.assertEqual(s2.state, 'CONFIRMED')
        self.assertIn('waiting for a retest', s2.reason)
        self.assertEqual(s2.last_signal_time, market_dt(DAY, '09:40'))
        self.assertTrue(s2.last_event_key.endswith(':CONFIRMED'))
        self.assertFalse(e2.pending_reconcile(SYM) and s2.state == 'RETRACTED')

    def test_state_change_is_stamped_with_the_real_clock_even_under_a_simulated_one(self):
        from datetime import datetime
        from unittest.mock import patch
        from radar.utils import IST
        fake = market_dt(DAY, '09:40') + timedelta(seconds=5)       # a practice session's clock: weeks away from now
        with patch('radar.engine.now_ist', return_value=fake):
            e, _ = self._confirmed_on_live_bars()
        st = e.states[SYM]
        self.assertLess(abs((datetime.now(IST) - st.state_changed_at).total_seconds()), 5)
        self.assertEqual(e.snapshot()['all'][0]['state_changed_at'], st.state_changed_at.isoformat())

    def test_an_old_bar_cannot_retract_a_real_retest(self):
        e, _ = self._confirmed_on_live_bars()
        obs = self._live(e, self.RETEST, 101.2)
        st = e.states[SYM]
        self.assertEqual(st.state, 'RETEST_READY')
        st.stop = 101.0                                     # the old BACK bar closed at 100.9, below this stop
        self._late(e, [self.WEAK, self.BACK], obs, 101.2)
        self.assertEqual(st.state, 'RETEST_READY')


class LiveMatchesSequentialTest(unittest.TestCase):
    """Property: when the official candles are identical to the live ones and merely arrive late, the live
    engine must end exactly where an in-order run of the same candles ends - same state, same ticket, same
    signals. This is what makes live trading follow the rule the backtests measure."""
    TIMES = ['09:25', '09:30', '09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10']

    def _bars(self, rng):
        px, out = 100.7, []
        for hhmm in self.TIMES:
            o = px
            cl = round(min(102.2, max(98.5, o + rng.uniform(-0.55, 0.55))), 2)      # both sides of the range
            hi, lo = round(max(o, cl) + rng.uniform(0, 0.15), 2), round(min(o, cl) - rng.uniform(0, 0.15), 2)
            out.append(c(hhmm, o, hi, lo, cl, rng.choice([8000, 12000, 30000, 40000])))
            px = cl
        return out

    # Once a retest is READY, a later candle that runs away from the entry or closes through the stop
    # withdraws it (`_check_retest_runaway` / `_check_retest_reversal`). Since the O-A4 fix that happens on
    # BOTH paths (it used to be reachable only from the live reconcile path, so this test had to switch it
    # off): the property is checked with the invalidation ON (shipped settings) and OFF (entry rule alone).
    INVALIDATION = ({}, {'retest_runaway_pct': 0, 'retest_reversal_invalidate': False})

    def _engine(self):
        e = base_engine()
        e.set_baseline(SYM, {k: 10000 for k in ['09:15', '09:20'] + self.TIMES})
        return e

    @staticmethod
    def _end_state(e):
        st = e.states[SYM]
        return (st.state, st.side, st.entry, st.stop, st.target, st.confirm_provisional, st.retest_provisional,
                st.last_signal_time, sorted(st.provisional_ts),
                [(ev.state, ev.time) for ev in e.events])

    def test_random_paths(self):
        from unittest.mock import patch
        for over in self.INVALIDATION:
            with patch.dict(CFG, over):
                seen = self._random_paths()
            if not over:
                self.assertTrue({'EXPIRED', 'RETRACTED'} & seen, seen)     # the invalidation really fired

    def _random_paths(self):
        import random
        seen, sides = set(), set()
        for seed in range(400):
            rng = random.Random(seed)
            bars = self._bars(rng)
            seq = self._engine()                                   # (a) official candles, in order, on time
            for b in bars:
                obs = b.at + timedelta(minutes=5, seconds=5)
                set_fresh_tick(seq, obs, price=b.close)
                seq.ingest_closed_bar(SYM, b, observed_at=obs, provisional=False)
            want = self._end_state(seq)
            seen.add(want[0])
            # (b) live candles; official copies `lag` bars late. `quiet`: each official copy first arrives
            # while the stock has had no tick for a minute (reconciliation must be deferred, not lost) and
            # is delivered again once ticks are back.
            for lag, quiet in ((1, False), (3, False), (len(bars), False), (2, True)):
                live, pending = self._engine(), []
                for i, b in enumerate(bars):
                    obs = b.at + timedelta(minutes=5, seconds=5)
                    set_fresh_tick(live, obs, price=b.close)
                    live.ingest_live_bar(SYM, b, observed_at=obs)
                    pending.append(b)
                    if (i + 1) % lag == 0 or i == len(bars) - 1:
                        late = obs + timedelta(seconds=20)
                        if quiet:
                            live.states[SYM].last_tick = Tick(SYM, b.close, late - timedelta(seconds=60))
                            for old in pending:
                                live.ingest_closed_bar(SYM, old, observed_at=late, provisional=False)
                        for old in pending:                        # the REST batch: oldest first
                            set_fresh_tick(live, late, price=b.close)
                            live.ingest_closed_bar(SYM, old, observed_at=late, provisional=False)
                        pending = []
                self.assertEqual(self._end_state(live), want,
                                 f'seed {seed}, official copies {lag} bar(s) late' + (', quiet feed' if quiet else ''))
            sides.add(want[1])
        self.assertTrue({'RETEST_READY', 'FAILED', 'CONFIRMED'} <= seen, seen)   # the paths really exercise the rule
        self.assertTrue({'LONG', 'SHORT'} <= sides, sides)
        return seen


class OfficialCopiesDifferTest(unittest.TestCase):
    """When the official candles DIFFER from the live ones the end state is not meant to equal an in-order
    run (a breakout the official candle cancels is finished for the day). What must still hold once every
    official copy is in: nothing is left pending, and every announced retest is either still standing or
    was explicitly closed out - never left on screen unsupported, never silently dropped."""
    CLOSERS = {'RETEST_WITHDRAWN', 'FAILED', 'EXPIRED', 'RISK_FAIL', 'RETRACTED'}

    def test_random_paths(self):
        import random
        helper = LiveMatchesSequentialTest()
        withdrawn = retracted = 0
        for seed in range(600):
            rng = random.Random(10_000 + seed)
            live_bars = helper._bars(rng)
            official = []
            for b in live_bars:                                   # the official candle disagrees a little, sometimes
                if rng.random() < 0.45:
                    cl = round(b.close + rng.uniform(-0.35, 0.35), 2)
                    b = Candle(b.at, b.open, round(max(b.high, cl), 2), round(min(b.low, cl), 2), cl,
                               rng.choice([b.volume, 8000, 30000]))
                official.append(b)
            for lag in (1, 3):
                e, pending = helper._engine(), []
                for i, (lb, ob) in enumerate(zip(live_bars, official)):
                    obs = lb.at + timedelta(minutes=5, seconds=5)
                    set_fresh_tick(e, obs, price=lb.close)
                    e.ingest_live_bar(SYM, lb, observed_at=obs)
                    pending.append(ob)
                    if (i + 1) % lag == 0 or i == len(live_bars) - 1:
                        late = obs + timedelta(seconds=20)
                        for old in pending:
                            set_fresh_tick(e, late, price=ob.close)
                            e.ingest_closed_bar(SYM, old, observed_at=late, provisional=False)
                        pending = []
                st, where = e.states[SYM], f'seed {seed}, lag {lag}'
                states = [ev.state for ev in e.events]
                # 1. nothing left pending
                self.assertFalse(st.confirm_provisional or st.retest_provisional, where)
                self.assertFalse(st.provisional_ts, where)
                # 2. every announced retest is still standing, or was closed out afterwards
                for i, s in enumerate(states):
                    if s != 'RETEST_READY':
                        continue
                    closed = any(x in self.CLOSERS for x in states[i + 1:])
                    standing = st.state == 'RETEST_READY' and 'RETEST_READY' not in states[i + 1:]
                    self.assertTrue(closed or standing, f'{where}: {states} -> {st.state}')
                # 3. a row that offers a trade has the levels to trade it; a row that does not, offers none
                if st.state == 'RETEST_READY':
                    self.assertTrue(st.entry and st.stop, where)
                if st.state in ('FAILED', 'EXPIRED', 'RETRACTED'):
                    self.assertIsNone(st.entry, f'{where}: {st.state} still carries a ticket')
                withdrawn += 'RETEST_WITHDRAWN' in states
                retracted += 'RETRACTED' in states
        self.assertGreater(withdrawn, 0); self.assertGreater(retracted, 0)       # the paths really disagree
