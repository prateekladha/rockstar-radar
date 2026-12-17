"""Late first start of the day (a broker login after the opening range): the bars the scanner never watched are
caught up from their official candles through the restart-gap path, so it ends where a scanner running since
09:15 would be. Driven through the REAL reconcile loop (radar/service.reconcile_history) with a fake FYERS
history adapter, a pinned clock and no real sleeping."""
import collections
import unittest
from datetime import timedelta
from unittest.mock import patch

from radar import service
from radar.engine import RadarEngine
from radar.models import Candle, Instrument, Tick
from radar.utils import market_dt
from tests.test_resume import CFG, DAY, SLOTS

ORH, ORL = 101.0, 99.5


def bar(hhmm, o, h, l, c, v=12000):
    return Candle(market_dt(DAY, hhmm), o, h, l, c, v)


def quiet(hhmm):                      # inside the range: no breakout, no failure
    return bar(hhmm, 100.4, 100.7, 100.2, 100.5)


class Stop(BaseException):
    pass


class Loop:
    """Runs reconcile_history on a virtual clock. `day[sym]` = that stock's official candles of the day."""

    def __init__(self, engine, day, start, ticking=None):
        self.e, self.day, self.clock = engine, day, {'now': start}
        self.calls, self.order = collections.Counter(), []
        self.ticking = ticking if ticking is not None else set(day)

    def run(self, until, max_calls=10_000):
        clock, e = self.clock, self.e

        class Adapter:
            class limit:
                daily, per_day = 0, 4500

            def history(_, symbol, res, start, end):
                self.calls[symbol] += 1
                self.order.append(symbol)
                if sum(self.calls.values()) > max_calls:
                    raise Stop()
                if symbol in self.ticking:     # the live feed is running for this stock
                    e.states[symbol].last_tick = Tick(symbol, 100.5, clock['now'] - timedelta(seconds=1))
                clock['now'] += timedelta(seconds=2.5)                 # the limiter's spacing
                return [c for c in self.day[symbol] if c.at + timedelta(minutes=5, seconds=12) <= clock['now']]

        class Journal:
            day = DAY

            def candle(self, *a):
                pass

            def anchor(self, *a):
                pass

        def sleep(s):
            clock['now'] += timedelta(seconds=s)
            if clock['now'] >= until:
                raise Stop()

        with patch.object(service, 'now_ist', side_effect=lambda: clock['now']), \
                patch.object(service.time, 'sleep', sleep), \
                patch.object(service.time, 'monotonic', lambda: clock['now'].timestamp()):
            try:
                service.reconcile_history(Adapter(), e, Journal(), 'u1')
            except Stop:
                pass


def engine_for(symbols):
    info = [Instrument(s, 'X', median_turnover_cr=150, daily_atr_pct=1.5, previous_close=100,
                       resistance=[104.0], support=[96.0]) for s in symbols]
    e = RadarEngine(info, CFG, DAY)
    for s in symbols:
        e.set_baseline(s, {k: 3000 for k in SLOTS})
    return e


def session(*extra):
    """The opening range (09:15) and quiet bars 09:20-09:30, then `extra`."""
    return [bar('09:15', 100, ORH, ORL, 100.5, 20000)] + [quiet(h) for h in ('09:20', '09:25', '09:30')] + list(extra)


class LateStartTest(unittest.TestCase):
    A, B = 'NSE:AAA-EQ', 'NSE:BBB-EQ'

    def test_a_breakout_before_the_login_is_caught_up_and_its_later_retest_trades(self):
        day = {self.A: session(bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000),      # breakout, closes 09:40
                               bar('09:40', 101.5, 101.9, 101.5, 101.8),             # above the range
                               bar('09:45', 101.8, 101.9, 101.55, 101.6))}           # in progress at 09:47
        e = engine_for(day)
        start = market_dt(DAY, '09:47') + timedelta(seconds=20)
        e.enable_late_start(start)
        loop = Loop(e, day, start)
        loop.run(market_dt(DAY, '09:49'))
        st = e.states[self.A]
        self.assertEqual(st.state, 'CONFIRMED')                    # recognised from its official candle
        self.assertEqual(st.confirmed_side, 'LONG')
        self.assertEqual(st.confirmed_at, market_dt(DAY, '09:40'))  # stamped with its own time
        loop.run(market_dt(DAY, '09:51'))                          # the 09:45 bar's official copy lands
        self.assertFalse(e.gap_pending(self.A))
        # the live feed then brings the retest (09:50 bar, closes 09:55)
        retest = bar('09:50', 101.6, 101.65, 101.0, 101.2)
        obs = market_dt(DAY, '09:55') + timedelta(seconds=2)
        st.last_tick = Tick(self.A, 101.2, obs - timedelta(seconds=1))
        e.ingest_live_bar(self.A, retest, observed_at=obs)
        self.assertEqual(st.state, 'RETEST_READY')                  # tradeable
        self.assertTrue(st.entry and st.stop)

    def test_a_retest_that_completed_before_the_login_is_never_tradeable(self):
        day = {self.B: [bar('09:15', 100, ORH, ORL, 100.5, 20000), quiet('09:20'), quiet('09:25'),
                        bar('09:30', 100.8, 101.4, 100.7, 101.3, 30000),            # breakout, closes 09:35
                        bar('09:35', 101.3, 101.35, 101.0, 101.2),                  # retest, closes 09:40
                        bar('09:40', 101.3, 101.5, 101.2, 101.4)]}
        e = engine_for(day)
        start = market_dt(DAY, '09:47') + timedelta(seconds=20)
        e.enable_late_start(start)
        Loop(e, day, start).run(market_dt(DAY, '09:49'))
        st = e.states[self.B]
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIn('too late to enter', st.reason)
        self.assertIsNone(st.entry)
        self.assertFalse([ev for ev in e.events if ev.state == 'RETEST_READY'])

    def test_without_the_catch_up_the_breakout_is_lost(self):
        """The bug being fixed: the same day without `enable_late_start` files the breakout bar unseen."""
        day = {self.A: session(bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000), bar('09:40', 101.5, 101.9, 101.5, 101.8))}
        e = engine_for(day)
        Loop(e, day, market_dt(DAY, '09:47') + timedelta(seconds=20)).run(market_dt(DAY, '09:49'))
        self.assertNotEqual(e.states[self.A].state, 'CONFIRMED')

    def test_a_failed_breakout_before_the_login_ends_the_setup(self):
        day = {self.A: session(bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000),
                               bar('09:40', 101.3, 101.35, 100.4, 100.5))}           # closed back inside
        e = engine_for(day)
        start = market_dt(DAY, '09:47') + timedelta(seconds=20)
        e.enable_late_start(start)
        Loop(e, day, start).run(market_dt(DAY, '09:49'))
        self.assertEqual(e.states[self.A].state, 'FAILED')

    def test_only_a_late_first_start_catches_up(self):
        or_end = market_dt(DAY, '09:20')
        self.assertFalse(service.is_late_first_start(market_dt(DAY, '09:08'), or_end, None, 0))     # normal morning
        self.assertFalse(service.is_late_first_start(market_dt(DAY, '09:17'), or_end, None, 0))     # inside the range
        self.assertTrue(service.is_late_first_start(market_dt(DAY, '09:47'), or_end, None, 0))
        self.assertFalse(service.is_late_first_start(market_dt(DAY, '09:47'), or_end, market_dt(DAY, '09:30'), 0))  # P2 resumed
        self.assertFalse(service.is_late_first_start(market_dt(DAY, '09:47'), or_end, None, 40))    # restarted, restored
        self.assertFalse(service.is_late_first_start(market_dt(DAY, '09:47'), or_end, None, 0, ran_today=True))  # restart, journal lost
        # and an engine started before the range ends marks nothing as its ranges are anchored
        day = {self.A: session(bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000))}
        e = engine_for(day)
        e.enable_late_start(market_dt(DAY, '09:12'))
        Loop(e, day, market_dt(DAY, '09:22')).run(market_dt(DAY, '09:23'))
        self.assertTrue(e.states[self.A].opening)
        self.assertFalse(e.states[self.A].gap_ts)


class AnchoredLateTest(unittest.TestCase):
    """A live copy of a bar after the range that arrived BEFORE the range was anchored (REST anchors can come
    minutes late) was stored but never tested; its official copy must get the breakout test."""
    A = 'NSE:AAA-EQ'

    def test_any_day_a_breakout_on_a_bar_seen_before_the_anchor_is_caught(self):
        e = engine_for([self.A])
        st = e.states[self.A]
        brk = bar('09:20', 100.8, 101.4, 100.7, 101.3, 30000)              # breakout bar, closes 09:25
        obs = market_dt(DAY, '09:25') + timedelta(seconds=1)
        st.last_tick = Tick(self.A, 101.3, obs - timedelta(seconds=1))
        e.ingest_live_bar(self.A, brk, observed_at=obs)                    # no range yet: stored, not judged
        self.assertIsNone(st.opening)
        anchor_at = market_dt(DAY, '09:26') + timedelta(seconds=47)        # the REST anchor arrives late
        st.last_tick = Tick(self.A, 101.3, anchor_at - timedelta(seconds=1))
        e.ingest_closed_bar(self.A, bar('09:15', 100, ORH, ORL, 100.5, 20000), observed_at=anchor_at)
        self.assertIn(int(brk.at.timestamp()), st.gap_ts)
        e.ingest_closed_bar(self.A, brk, observed_at=anchor_at)            # its official copy, same fetch
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual(st.confirmed_at, market_dt(DAY, '09:25'))

    def test_a_late_start_catches_a_breakout_on_the_bar_in_progress_at_the_start(self):
        e = engine_for([self.A])
        st = e.states[self.A]
        start = market_dt(DAY, '09:47')
        e.enable_late_start(start)
        partial = bar('09:45', 100.6, 100.7, 100.5, 100.6, 900)             # the fresh feed's partial bar
        obs = market_dt(DAY, '09:50') + timedelta(seconds=1)
        st.last_tick = Tick(self.A, 101.3, obs)
        e.ingest_live_bar(self.A, partial, observed_at=obs)                # before the range is anchored
        fetch = market_dt(DAY, '09:50') + timedelta(seconds=45)
        st.last_tick = Tick(self.A, 101.3, fetch - timedelta(seconds=1))
        for c in session(quiet('09:35'), quiet('09:40'), bar('09:45', 100.6, 101.4, 100.5, 101.3, 30000)):
            e.ingest_closed_bar(self.A, c, observed_at=fetch)               # the first REST fetch, in order
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual(st.confirmed_at, market_dt(DAY, '09:50'))

    def test_a_late_start_also_catches_a_live_bar_after_the_start_that_beat_the_anchor(self):
        # start 09:47; the 09:50 bar (a breakout) arrives live at 09:55:01, before this stock's anchor at 09:55:30
        e = engine_for([self.A])
        st = e.states[self.A]
        e.enable_late_start(market_dt(DAY, '09:47'))
        brk = bar('09:50', 100.8, 101.4, 100.7, 101.3, 30000)
        obs = market_dt(DAY, '09:55') + timedelta(seconds=1)
        st.last_tick = Tick(self.A, 101.3, obs)
        e.ingest_live_bar(self.A, brk, observed_at=obs)
        fetch = market_dt(DAY, '09:55') + timedelta(seconds=30)
        st.last_tick = Tick(self.A, 101.3, fetch - timedelta(seconds=1))
        for c in session(quiet('09:35'), quiet('09:40'), quiet('09:45'), brk):
            e.ingest_closed_bar(self.A, c, observed_at=fetch)
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertEqual(st.confirmed_at, market_dt(DAY, '09:55'))

    def test_a_stock_anchored_on_time_is_untouched(self):
        e = engine_for([self.A])
        st = e.states[self.A]
        e.ingest_closed_bar(self.A, bar('09:15', 100, ORH, ORL, 100.5, 20000), observed_at=market_dt(DAY, '09:20') + timedelta(seconds=13))
        self.assertFalse(st.gap_ts)


class RanEarlierTodayTest(unittest.TestCase):
    def test_an_alive_stamp_or_todays_signals_mean_this_is_a_restart(self):
        import os, tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        events = tmp / 'signals.csv'
        journal = type('J', (), {'events_path': events})()
        with patch.dict(os.environ, {'RADAR_TICKSTORE_DIR': str(tmp)}):
            self.assertFalse(service._ran_earlier_today(journal, DAY, 'u1'))           # nothing: a first start
            events.write_text('time_ist,symbol\n')
            self.assertFalse(service._ran_earlier_today(journal, DAY, 'u1'))           # header only
            events.write_text('time_ist,symbol\n2026-11-05 09:35:00,NSE:AAA-EQ\n')
            self.assertTrue(service._ran_earlier_today(journal, DAY, 'u1'))
            events.unlink()
            p = service._alive_path(str(tmp), DAY, 'u1'); p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(market_dt(DAY, '09:40').isoformat())
            self.assertTrue(service._ran_earlier_today(journal, DAY, 'u1'))
            self.assertFalse(service._ran_earlier_today(journal, DAY, 'u3'))           # another scanner's stamp


class LateStartBudgetTest(unittest.TestCase):
    def test_every_range_first_every_stock_served_none_fetched_forever(self):
        syms = [f'NSE:S{i:02d}-EQ' for i in range(30)]
        day = {s: session(*[quiet(h) for h in ('09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10')]) for s in syms}
        e = engine_for(syms)
        start = market_dt(DAY, '10:05') + timedelta(seconds=30)
        e.enable_late_start(start)
        silent = syms[-1]                                          # never ticks: its gap bars keep being deferred
        loop = Loop(e, day, start, ticking=set(syms) - {silent})
        loop.run(market_dt(DAY, '10:12'))
        self.assertEqual(set(loop.order[:30]), set(syms))           # all 30 ranges come first, one fetch each
        self.assertTrue(all(e.states[s].opening for s in syms))
        self.assertFalse([s for s in syms if s != silent and e.gap_pending(s)])   # everyone else caught up
        self.assertTrue(all(loop.calls[s] <= 3 for s in syms if s != silent))
        self.assertLessEqual(loop.calls[silent], 1 + 6 + 2)        # bounded retries, plus one per new bar
        self.assertLess(sum(loop.calls.values()), 30 * 3)


    def test_a_range_that_never_anchors_does_not_hold_the_catch_up_back(self):
        syms = [f'NSE:S{i:02d}-EQ' for i in range(10)]
        day = {s: session(*[quiet(h) for h in ('09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10')]) for s in syms}
        day[syms[0]] = []                                           # FYERS returns nothing for this one, ever
        e = engine_for(syms)
        start = market_dt(DAY, '10:05') + timedelta(seconds=30)
        e.enable_late_start(start)
        late = set(syms[1:4])                                       # these start ticking only at 10:07
        loop = Loop(e, day, start, ticking=set(syms[4:]))
        loop.run(market_dt(DAY, '10:07'))
        loop.ticking |= late
        loop.run(market_dt(DAY, '10:09'))
        self.assertFalse([s for s in syms[1:] if e.gap_pending(s, upto=int(market_dt(DAY, '10:00').timestamp()))])
        self.assertGreaterEqual(loop.calls[syms[0]], 2)              # still retried (about every 80 s)
        self.assertLessEqual(loop.calls[syms[0]], 4)



class LateStartSmcTest(unittest.TestCase):
    A = 'NSE:AAA-EQ'

    def smc_with(self, candles):
        from radar.smc_engine import SMCEngine
        smc = SMCEngine([Instrument(self.A, 'X', median_turnover_cr=150, daily_atr_pct=1.5, previous_close=100)], CFG)
        smc.load_historical_candles(self.A, candles)
        return smc

    def test_todays_bars_before_the_start_are_merged_in_time_order_once_and_replace_a_partial_live_copy(self):
        from datetime import datetime as _dt
        prior = [Candle(_dt(2026, 11, 4, 9, 15, tzinfo=market_dt(DAY, '09:15').tzinfo) + timedelta(minutes=5 * k),
                        100, 101, 99, 100, 5000) for k in range(120)]           # the morning seed: earlier session
        partial = bar('09:45', 100.6, 100.7, 100.5, 100.6, 900)                  # live copy of the bar in progress
        live_after = bar('09:50', 100.6, 100.9, 100.4, 100.8)                    # a live bar after the start
        smc = self.smc_with(prior + [partial])
        smc.process_candle(self.A, live_after)
        official = session(quiet('09:35'), quiet('09:40'), bar('09:45', 100.5, 101.2, 100.3, 101.0, 30000))
        new = service.merge_bars_into_smc(smc, self.A, official)
        st = smc.states[self.A]
        times = [c.at for c in st.candles]
        self.assertEqual(times, sorted(times))                                     # time order
        self.assertEqual(len(times), len(set(times)))                              # nothing twice
        self.assertEqual(new, 6)                                                   # 09:15-09:40 were new; 09:45 replaced
        got = {c.at: c for c in st.candles}
        self.assertEqual(got[market_dt(DAY, '09:45')].volume, 30000)               # the official copy won
        self.assertIs(got[market_dt(DAY, '09:50')], live_after)                    # the live bar after the start stays
        self.assertEqual(service.merge_bars_into_smc(smc, self.A, official), 0)    # idempotent

    def test_the_reconcile_loop_gives_smc_the_pre_start_bars_once_and_only_on_a_late_start(self):
        day = {self.A: session(quiet('09:35'), quiet('09:40'), quiet('09:45'), quiet('09:50'), quiet('09:55'))}
        fed = []
        for late in (True, False):
            fed.clear()
            e = engine_for(day)
            start = market_dt(DAY, '09:47') + timedelta(seconds=20)
            if late:
                e.enable_late_start(start)
            loop = Loop(e, day, start)
            with patch.object(service, 'reconcile_history',
                              (lambda real: (lambda *a, **k: real(*a, on_late_bars=lambda s_, bs: fed.extend(b.at for b in bs))))(service.reconcile_history)):
                loop.run(market_dt(DAY, '09:56'))
            if late:
                want = [market_dt(DAY, h) for h in ('09:15', '09:20', '09:25', '09:30', '09:35', '09:40', '09:45')]
                self.assertEqual(sorted(fed), want)                             # up to the bar in progress, once each
            else:
                self.assertEqual(fed, [])



class SilentStockTest(unittest.TestCase):
    """A stock that never ticks after a late start (illiquid, or its feed is down) must not be re-fetched all
    day: its gap bars are judged from their official candles after a few deferrals - never tradeable."""

    def test_silent_stocks_stop_costing_requests_and_their_past_is_still_judged(self):
        syms = [f'NSE:S{i:02d}-EQ' for i in range(40)]
        hours = [(market_dt(DAY, '09:20') + timedelta(minutes=5 * k)).strftime('%H:%M') for k in range(1, 30)]  # 09:25..11:40
        day = {s: [bar('09:15', 100, ORH, ORL, 100.5, 20000)] + [quiet(h) for h in ['09:20'] + hours] for s in syms}
        brk = syms[0]                                               # silent, broke out at 09:35 before the start
        day[brk] = [bar('09:15', 100, ORH, ORL, 100.5, 20000)] + [quiet(h) for h in ('09:20', '09:25', '09:30')] + \
            [bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000)] + [bar(h, 101.5, 101.9, 101.5, 101.8) for h in hours[3:]]
        e = engine_for(syms)
        start = market_dt(DAY, '10:30')
        e.enable_late_start(start)
        silent = set(syms[:10])
        loop = Loop(e, day, start, ticking=set(syms) - silent)
        loop.run(market_dt(DAY, '10:45'))
        after_catch_up = {s: loop.calls[s] for s in silent}
        loop.run(market_dt(DAY, '11:30'))
        self.assertLessEqual(max(after_catch_up.values()), 8)        # a few deferrals, then judged
        self.assertEqual({s: loop.calls[s] for s in silent}, after_catch_up)   # and no more fetches after that
        # (before the fix: about 18 an hour each, all day)
        self.assertFalse([s for s in silent if e.gap_pending(s, upto=int(market_dt(DAY, '10:25').timestamp()))])
        self.assertEqual(e.states[brk].confirmed_side, 'LONG')       # its past breakout is recorded (then expires: no retest)

    def test_a_fresh_retest_judged_without_a_live_price_is_never_tradeable(self):
        e = engine_for(['NSE:AAA-EQ'])
        st = e.states['NSE:AAA-EQ']
        start = market_dt(DAY, '09:42')
        e.enable_late_start(start)
        bars = session(bar('09:35', 101.3, 101.35, 101.0, 101.2))       # retest bar in progress at the start
        bars[3] = bar('09:30', 100.8, 101.4, 100.7, 101.3, 30000)        # breakout, closes 09:35
        when = market_dt(DAY, '09:40') + timedelta(seconds=15)           # the 09:35 bar's official copy is fresh
        for k in range(3):                                               # three deliveries, never a tick
            for c in bars:
                e.ingest_closed_bar('NSE:AAA-EQ', c, observed_at=when + timedelta(seconds=10 * k))
        self.assertEqual(st.confirmed_side, 'LONG')
        self.assertEqual(st.state, 'EXPIRED')
        self.assertIn('no live price', st.reason)
        self.assertIsNone(st.entry)

    def test_the_restart_resume_gap_gets_the_same_treatment(self):
        from radar.resume import _mark_gap_for_reconcile
        e = engine_for(['NSE:AAA-EQ'])
        st = e.states['NSE:AAA-EQ']
        for c in session():
            e.ingest_closed_bar('NSE:AAA-EQ', c, observed_at=c.at + timedelta(minutes=5, seconds=13))
        _mark_gap_for_reconcile(e, market_dt(DAY, '09:36'), market_dt(DAY, '09:50'))
        brk = bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000)
        for k in range(3):                                               # no tick since the restart
            e.ingest_closed_bar('NSE:AAA-EQ', brk, observed_at=market_dt(DAY, '09:50') + timedelta(seconds=10 * k))
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertNotIn(int(brk.at.timestamp()), st.provisional_ts)


class SmcNoDuplicateTest(unittest.TestCase):
    def test_a_live_copy_of_a_bar_smc_already_holds_is_ignored(self):
        from radar.smc_engine import SMCEngine
        smc = SMCEngine([Instrument('NSE:AAA-EQ', 'X', median_turnover_cr=150, daily_atr_pct=1.5, previous_close=100)], CFG)
        official = session(bar('09:45', 100.5, 101.2, 100.3, 101.0, 30000))
        service.merge_bars_into_smc(smc, 'NSE:AAA-EQ', official)
        smc.process_candle('NSE:AAA-EQ', bar('09:45', 100.6, 100.7, 100.5, 100.6, 900))   # the late live flush
        times = [c.at for c in smc.states['NSE:AAA-EQ'].candles]
        self.assertEqual(len(times), len(set(times)))
        self.assertEqual(smc.states['NSE:AAA-EQ'].candles[-1].volume, 30000)
        smc.process_candle('NSE:AAA-EQ', bar('09:50', 101.0, 101.3, 100.9, 101.2))      # the next bar is taken
        self.assertEqual(smc.states['NSE:AAA-EQ'].candles[-1].at, market_dt(DAY, '09:50'))


if __name__ == '__main__':
    unittest.main()


class LiveBarWaitsForGapTest(unittest.TestCase):
    """Fresh review: after a late start a stock's first REST fetch can land before its first tick, so its gap bars are
    deferred. A live bar arriving before they are re-judged must not confirm a breakout the gap shows already failed."""

    def test_a_live_bar_cannot_confirm_over_a_failed_gap(self):
        from radar.models import Tick
        A = 'NSE:AAA-EQ'
        e = engine_for([A]); st = e.states[A]
        start = market_dt(DAY, '09:47') + timedelta(seconds=20)
        e.enable_late_start(start)
        day = session(bar('09:35', 100.8, 101.4, 100.7, 101.3, 30000),     # breakout closes 09:40
                      bar('09:40', 101.3, 101.35, 100.4, 100.5))          # back inside -> FAILED
        fetch = start + timedelta(seconds=1)
        for c in day:
            e.ingest_closed_bar(A, c, observed_at=fetch)                    # no tick yet: deferred
        obs = market_dt(DAY, '09:50') + timedelta(seconds=1)
        st.last_tick = Tick(A, 101.5, obs - timedelta(seconds=1))
        live = bar('09:45', 100.9, 101.6, 100.8, 101.5, 40000)              # closes beyond ORH again
        e.ingest_live_bar(A, live, observed_at=obs)
        self.assertNotEqual(st.state, 'CONFIRMED')
        f2 = obs + timedelta(seconds=30); st.last_tick = Tick(A, 101.5, f2 - timedelta(seconds=1))
        for c in day + [live]:
            e.ingest_closed_bar(A, c, observed_at=f2)
        self.assertEqual(st.state, 'FAILED')
