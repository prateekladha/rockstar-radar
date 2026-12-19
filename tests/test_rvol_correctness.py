"""RVOL correctness (audit F-A11, F-B4, F-B5, F-B6, F-B8, F-B12, O-B7, O-B8, O-B9).

Definitions under test (radar/rvol.py):
- ORB  = per_bar   : this bar's volume / median volume of the same clock slot over the last `rvol_length`
                     REGULAR prior sessions.
- SMC  = cumulative: today's volume 09:15 -> this bar (inclusive) / mean over the last `rvol_length` REGULAR
                     prior sessions of their volume 09:15 -> the same slot.
Only bars starting in 09:15-15:25 count, one per timestamp; a session that does not cover the regular day
(Muhurat, half day, truncated download) is not one of the `rvol_length` sessions.
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from radar import rvol as R
from radar.aggregator import LiveCandleBuilder
from radar.confluence_stack import compute_confluence_stack
from radar.engine import RadarEngine
from radar.models import Candle, Instrument, Tick
from radar.smc_engine import SMCEngine
from radar.utils import IST, load_config, market_dt

SYM = 'NSE:X-EQ'


def day_bars(d: date, vol=1000, start='09:15', end='15:25', step=5, mult=1.0):
    t, stop, out, i = market_dt(d, start), market_dt(d, end), [], 0
    while t <= stop:
        px = 100 + (i % 5) * 0.2
        out.append(Candle(t, px, px + 0.5, px - 0.5, px + 0.1, int((vol + i) * mult)))
        t += timedelta(minutes=step); i += 1
    return out


def weekdays(first: date, n: int) -> list[date]:
    out, d = [], first
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def hand_cum(prior_days: list[list[Candle]], today: list[Candle]) -> float:
    """Independent cumulative RVOL at today's last bar."""
    k = len(today)
    num = sum(c.volume for c in today)
    den = sum(sum(c.volume for c in s[:k]) for s in prior_days) / len(prior_days)
    return round(num / den, 4)


class BaselineDefinitionTests(unittest.TestCase):
    def test_bars_outside_the_session_and_duplicates_do_not_count(self):
        days = weekdays(date(2026, 12, 1), 4)
        hist = []
        for d in days[:3]:
            hist += day_bars(d)
            hist += [Candle(market_dt(d, '09:05'), 1, 1, 1, 1, 999999),       # pre-open bar (live builder)
                     Candle(market_dt(d, '15:30'), 1, 1, 1, 1, 888888),       # FYERS post-close bars
                     Candle(market_dt(d, '15:35'), 1, 1, 1, 1, 777777)]
        hist += day_bars(days[0])[:3]                                          # duplicated bars
        bl = R.build_baseline(hist, days[3], length=3)
        clean = R.build_baseline([c for d in days[:3] for c in day_bars(d)], days[3], length=3)
        self.assertEqual(bl['cum'], clean['cum'])
        self.assertEqual(bl['bar'], clean['bar'])
        self.assertNotIn('15:30', bl['cum'])
        # today: a pre-open bar in the buffer is not today's volume
        today = [Candle(market_dt(days[3], '09:05'), 1, 1, 1, 1, 50000)] + day_bars(days[3], mult=2)[:6]
        cfg = R.RvolConfig(mode='cumulative', length=3)
        self.assertEqual(R.rvol_from_candles(cfg, hist + today),
                         hand_cum([day_bars(d) for d in days[:3]], day_bars(days[3], mult=2)[:6]))

    def test_baseline_is_the_last_n_regular_sessions(self):
        days = weekdays(date(2026, 11, 2), 8)
        hist = [c for d in days[:7] for c in day_bars(d)]
        muhurat = day_bars(date(2026, 11, 8), vol=5, start='14:20', end='15:25')     # Sunday, one hour
        half = day_bars(days[6], vol=5, end='12:00')                                # truncated session
        hist = [c for d in days[:6] for c in day_bars(d, vol=1000 + 100 * days.index(d))] + muhurat + half
        bl = R.build_baseline(hist, days[7], length=3)
        self.assertEqual(bl['sessions'], 3)
        want = [day_bars(d, vol=1000 + 100 * days.index(d)) for d in days[3:6]]     # NOT Muhurat / half day
        self.assertAlmostEqual(bl['cum']['15:25'], sum(sum(c.volume for c in s) for s in want) / 3)
        self.assertEqual((bl['length'], bl['cutoff'], bl['open'], bl['step']), (3, days[7].isoformat(), 555, 5))

    def test_a_session_starting_late_is_not_regular(self):
        days = weekdays(date(2026, 12, 1), 5)
        hist = [c for d in days[:3] for c in day_bars(d)] + day_bars(days[3], start='09:40')
        self.assertEqual(R.build_baseline(hist, days[4], length=10)['sessions'], 3)
        hist = [c for d in days[:3] for c in day_bars(d)] + day_bars(days[3], start='09:20')    # one bar short: kept
        self.assertEqual(R.build_baseline(hist, days[4], length=10)['sessions'], 4)

    def test_a_baseline_is_tied_to_its_lookback(self):
        days = weekdays(date(2026, 12, 1), 6)
        bl = R.build_baseline([c for d in days[:5] for c in day_bars(d)], days[5], length=5)
        self.assertTrue(R.is_current_baseline(bl, 5))
        self.assertFalse(R.is_current_baseline(bl, 10))
        self.assertFalse(R.baseline_fits(bl, R.RvolConfig(mode='cumulative', length=10), days[5]))
        self.assertFalse(R.baseline_fits(bl, R.RvolConfig(mode='cumulative', length=5), days[4]))
        self.assertTrue(R.baseline_fits(bl, R.RvolConfig(mode='cumulative', length=5), days[5]))

    def test_cumulative_is_withheld_while_todays_bars_have_a_hole(self):
        days = weekdays(date(2026, 12, 1), 4)
        hist = [c for d in days[:3] for c in day_bars(d)]
        bl = R.build_baseline(hist, days[3], length=3)
        today = day_bars(days[3])
        cfg = R.RvolConfig(mode='cumulative', length=3)
        restarted = today[:1] + today[21:25]           # 09:15 restored, then live bars from 11:00 (restart)
        self.assertIsNone(R.rvol_today(cfg, bl, restarted))
        self.assertEqual(R.rvol_today(cfg, bl, today[:25]), hand_cum([day_bars(d) for d in days[:3]], today[:25]))
        # per-bar needs only the bar itself
        self.assertIsNotNone(R.rvol_today(R.RvolConfig(mode='per_bar', length=3), bl, restarted))


class OrbBaselineCacheTests(unittest.TestCase):
    class Adapter:
        def __init__(self, days):
            self.days, self.calls = days, 0

        def history(self, symbol, resolution, frm, to):
            self.calls += 1
            return [c for d in self.days for c in day_bars(d)]

    def test_cache_is_keyed_by_lookback(self):
        from radar import service
        days = weekdays(date(2026, 11, 2), 12)
        today = days[-1]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(service, 'ROOT', Path(tmp)):
            (Path(tmp) / 'data').mkdir()
            ad = self.Adapter(days[:-1])
            cfg = dict(load_config(), use_one_minute_candles=False, rvol_length=5)
            b5 = service.build_baselines(ad, [SYM], today, cfg)
            self.assertEqual(b5[SYM]['length'], 5)
            cfg10 = dict(cfg, rvol_length=10)
            b10 = service.build_baselines(ad, [SYM], today, cfg10)           # must NOT reuse the 5-session one
            self.assertEqual((b10[SYM]['length'], b10[SYM]['sessions']), (10, 10))
            self.assertNotEqual(service.cache_path(today, 5, 5), service.cache_path(today, 5, 10))
            calls = ad.calls
            service.build_baselines(ad, [SYM], today, cfg10)                  # same lookback: cache reused
            self.assertEqual(ad.calls, calls)
            eng = RadarEngine([Instrument(symbol=SYM)], cfg10, today)
            self.assertEqual(service.load_existing_baselines(eng, today), 1)
            self.assertEqual(eng.baselines[SYM]['length'], 10)

    def test_a_day_recorded_before_lookback_keys_still_replays_its_baselines(self):
        from radar import service
        today = date(2026, 12, 10)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(service, 'ROOT', Path(tmp)):
            (Path(tmp) / 'data').mkdir()
            legacy = {'v': 2, 'sessions': 10, 'bar': {'09:15': 100.0}, 'cum': {'09:15': 100.0}}
            service.cache_path(today, 5).write_text(json.dumps({SYM: legacy}))
            eng = RadarEngine([Instrument(symbol=SYM)], dict(load_config(), use_one_minute_candles=False), today)
            self.assertEqual(service.load_existing_baselines(eng, today), 1)


class SmcRvolTests(unittest.TestCase):
    CFG = {'rvol_length': 10, 'smc_rvol_mode': 'cumulative'}

    def test_smc_uses_the_full_lookback_baseline_not_its_short_seed(self):
        days = weekdays(date(2026, 11, 2), 12)
        today = days[-1]
        prior = [day_bars(d, vol=1000 + 50 * i) for i, d in enumerate(days[:-1])]
        eng = SMCEngine([Instrument(symbol=SYM)], dict(self.CFG))
        eng.load_historical_candles(SYM, [c for s in prior[-3:] for c in s])   # the SMC seed: ~3 sessions
        eng.set_rvol_baseline(SYM, R.build_baseline([c for s in prior for c in s], today, 10))
        bars = day_bars(today, vol=3000)[:30]
        for c in bars:
            eng.process_candle(SYM, c)
        st = eng.states[SYM]
        got = compute_confluence_stack(st, 'LONG', rvol_cfg=R.RvolConfig(mode='cumulative', length=10),
                                       session_date=today)['rvol_cum']
        self.assertEqual(got, hand_cum(prior[-10:], bars))
        # a baseline built for another day is not used
        eng.set_rvol_baseline(SYM, R.build_baseline([c for s in prior for c in s], days[-2], 10))
        st.rvol_cache.clear()
        other = compute_confluence_stack(st, 'LONG', rvol_cfg=R.RvolConfig(mode='cumulative', length=10),
                                         session_date=today)['rvol_cum']
        self.assertEqual(other, hand_cum(prior[-3:], bars))                  # falls back to the seed's sessions


class AggregatorGapTests(unittest.TestCase):
    D = date(2026, 12, 17)

    def tick(self, hhmm, secs, price, cum, sym=SYM):
        return Tick(sym, price, market_dt(self.D, hhmm) + timedelta(seconds=secs), daily_volume=cum)

    def feed(self, b, ticks):
        out = []
        for t in ticks:
            b.flush_completed(t.time, grace_seconds=2.0)
            c = b.add_tick(t)
            if c is not None:
                out.append(c)
        return out

    def background(self, start, end, sym='NSE:OTHER-EQ'):
        """A liquid stock ticking every 5 s: the feed is up whenever it ticks."""
        t, out = market_dt(self.D, start), []
        while t < market_dt(self.D, end):
            out.append(Tick(sym, 50, t, daily_volume=1))
            t += timedelta(seconds=5)
        return out

    def test_a_feed_outage_does_not_pile_its_volume_into_one_bar_and_keeps_the_day_total(self):
        gaps, bars = [], []
        b = LiveCandleBuilder(on_bar=lambda s, c: bars.append(c) if s == SYM else None,
                              on_gap=lambda s, t, v: gaps.append((s, t, v)))
        x = [self.tick('10:00', 1, 100, 10000), self.tick('10:04', 50, 100, 10500), self.tick('10:05', 1, 100, 10600),
             self.tick('10:09', 0, 100, 11000)]
        # whole feed silent 10:10-10:30 while 90,000 shares trade; then normal again
        y = [self.tick('10:30', 5, 101, 101000), self.tick('10:34', 0, 101, 101500), self.tick('10:35', 1, 101, 101600)]
        ticks = sorted(x + y + self.background('10:00', '10:10') + self.background('10:30', '10:36'), key=lambda t: t.time)
        self.feed(b, ticks)
        after = [c for c in bars if c.at == market_dt(self.D, '10:30')][0]
        self.assertEqual(after.volume, 500)                                   # not 90,500
        self.assertEqual(gaps, [(SYM, market_dt(self.D, '10:30'), 90000)])    # ... and not lost
        first_tick_cum = 10000
        self.assertEqual(sum(c.volume for c in bars) + sum(v for _s, _t, v in gaps), 101500 - first_tick_cum)

    def test_an_outage_across_a_bar_boundary_is_a_gap_too(self):
        gaps, bars = [], []
        b = LiveCandleBuilder(on_bar=lambda s, c: bars.append(c) if s == SYM else None,
                              on_gap=lambda s, t, v: gaps.append((s, t, v)))
        x = [self.tick('11:00', 1, 100, 1000), self.tick('11:03', 20, 100, 2000),          # last before 11:03:30
             self.tick('11:06', 0, 100, 9000), self.tick('11:09', 50, 100, 9500), self.tick('11:10', 1, 100, 9600)]
        ticks = sorted(x + self.background('11:00', '11:03')
                       + self.background('11:06', '11:11'), key=lambda t: t.time)
        self.feed(b, ticks)
        b05 = [c for c in bars if c.at == market_dt(self.D, '11:05')][0]
        self.assertEqual(b05.volume, 500)
        self.assertEqual(gaps, [(SYM, market_dt(self.D, '11:05'), 7000)])

    def test_a_partial_outage_of_one_stock_is_a_gap_too(self):
        gaps, bars = [], []
        b = LiveCandleBuilder(on_bar=lambda s, c: bars.append(c) if s == SYM else None,
                              on_gap=lambda s, t, v: gaps.append((s, t, v)))
        # the rest of the feed keeps ticking; this stock's ticks stop 11:02:30-11:22:40 while 80,000 shares trade
        x = [self.tick('11:00', 1, 100, 10000), self.tick('11:02', 29, 100, 12000),
             self.tick('11:22', 41, 100, 92000), self.tick('11:24', 50, 100, 93000), self.tick('11:25', 1, 100, 93100)]
        self.feed(b, sorted(x + self.background('11:00', '11:26'), key=lambda t: t.time))
        b20 = [c for c in bars if c.at == market_dt(self.D, '11:20')][0]
        self.assertEqual(b20.volume, 1000)                                   # its own volume, not 81,000
        self.assertEqual(gaps, [(SYM, market_dt(self.D, '11:20'), 80000)])   # the day total keeps it

    def test_a_tick_without_day_volume_never_resets_the_running_total(self):
        bars = []
        b = LiveCandleBuilder(on_bar=lambda s, c: bars.append(c) if s == SYM else None, on_gap=lambda *a: None)
        x = [self.tick('11:00', 1, 100, 10000), self.tick('11:02', 29, 100, 12000),
             self.tick('11:22', 41, 100, 0),                                  # day volume missing on the first tick
             self.tick('11:24', 50, 100, 93000), self.tick('11:25', 1, 100, 93100), self.tick('11:29', 59, 100, 94000),
             self.tick('11:30', 1, 100, 94100)]
        for bg in (self.background('11:00', '11:31'),                               # partial outage
                   self.background('11:00', '11:02') + self.background('11:23', '11:31')):   # whole feed down
            bars.clear()
            b = LiveCandleBuilder(on_bar=lambda s, c: bars.append(c) if s == SYM else None, on_gap=lambda *a: None)
            self.feed(b, sorted(x + bg, key=lambda t: t.time))
            self.check_no_reset(bars)

    def check_no_reset(self, bars):
        vols = {c.at.strftime('%H:%M'): c.volume for c in bars}
        self.assertLessEqual(vols['11:20'], 93000 - 12000)
        self.assertEqual(vols['11:25'], 94000 - 93000)                       # not the whole day (~94,000)
        self.assertTrue(all(v >= 0 for v in vols.values()))

    def test_a_stock_silent_for_less_than_a_whole_bar_is_not_a_gap(self):
        gaps = []
        b = LiveCandleBuilder(on_gap=lambda s, t, v: gaps.append((s, t, v)))
        x = [self.tick('10:00', 1, 100, 1000), self.tick('10:08', 7, 100, 1300), self.tick('10:10', 1, 100, 1400)]
        self.feed(b, sorted(x + self.background('10:00', '10:26'), key=lambda t: t.time))
        self.assertEqual(gaps, [])                     # the feed ran all along: no trade, nothing misplaced

    def test_the_pre_open_is_not_a_gap(self):
        gaps = []
        b = LiveCandleBuilder(on_gap=lambda s, t, v: gaps.append((s, t)))
        b.add_tick(self.tick('09:03', 0, 100, 0))
        b.add_tick(self.tick('09:09', 17, 100, 73719))              # pre-open auction volume
        b.add_tick(self.tick('09:15', 0, 100, 80000))
        b.add_tick(self.tick('09:19', 59, 100, 869216))
        bar = b.add_tick(self.tick('09:20', 0, 100, 870000))
        self.assertEqual(bar.at, market_dt(self.D, '09:15'))
        self.assertEqual(bar.volume, 869216 - 73719)                 # = the official 09:15 candle's volume
        self.assertEqual(gaps, [])

    def test_smc_cumulative_stays_exact_through_an_outage_without_any_request(self):
        days = weekdays(date(2026, 11, 2), 12)
        today = days[-1]
        prior = [day_bars(d, vol=1000 + 37 * i) for i, d in enumerate(days[:-1])]
        official = day_bars(today, vol=2500)
        eng = SMCEngine([Instrument(symbol=SYM)], {'rvol_length': 10, 'smc_rvol_mode': 'cumulative'})
        eng.load_historical_candles(SYM, [c for s in prior[-3:] for c in s])
        eng.set_rvol_baseline(SYM, R.build_baseline([c for s in prior for c in s], today, 10))
        for c in official[:22]:                         # 09:15 .. 11:00
            eng.process_candle(SYM, c)
        lost = sum(c.volume for c in official[22:25])   # 11:05, 11:10, 11:15: feed down, no bars
        eng.add_unbarred_volume(SYM, official[25].at, lost)
        for c in official[25:30]:
            eng.process_candle(SYM, c)
        got = compute_confluence_stack(eng.states[SYM], 'LONG', rvol_cfg=R.RvolConfig(mode='cumulative', length=10),
                                       session_date=today)['rvol_cum']
        self.assertEqual(got, hand_cum(prior[-10:], official[:30]))


class SmcCatchUpTests(unittest.TestCase):
    """A mid-session restart: SMC must end with exactly the continuous run's cumulative RVOL."""

    def setUp(self):
        self.days = weekdays(date(2026, 11, 2), 12)
        self.today = self.days[-1]
        self.prior = [day_bars(d, vol=1000 + 37 * i) for i, d in enumerate(self.days[:-1])]
        self.official = day_bars(self.today, vol=2500)
        self.base = R.build_baseline([c for s in self.prior for c in s], self.today, 10)
        self.cfg = R.RvolConfig(mode='cumulative', length=10)

    def engine(self):
        eng = SMCEngine([Instrument(symbol=SYM)], {'rvol_length': 10, 'smc_rvol_mode': 'cumulative'})
        eng.load_historical_candles(SYM, [c for s in self.prior[-3:] for c in s])
        eng.set_rvol_baseline(SYM, self.base)
        return eng

    def rvol(self, eng):
        return compute_confluence_stack(eng.states[SYM], 'LONG', rvol_cfg=self.cfg, session_date=self.today)['rvol_cum']

    def adapter(self, fail=()):
        test = self

        class Adapter:
            calls = 0

            def history(s, symbol, res, frm, to):
                s.calls += 1
                if s.calls <= len(fail):
                    raise fail[s.calls - 1]
                return [c for c in test.official if c.at.timestamp() <= to]
        return Adapter()

    def test_restart_at_11_then_catch_up_matches_the_continuous_run(self):
        from radar.service import SmcCatchUp
        cont = self.engine()
        for c in self.official[:30]:
            cont.process_candle(SYM, c)
        want = self.rvol(cont)
        self.assertEqual(want, hand_cum(self.prior[-10:], self.official[:30]))

        eng = self.engine()                                  # restarted at 11:02 (bar 11:00 in progress)
        eng.process_candle(SYM, self.official[0])            # the ORB journal had only the opening-range bar
        cu = SmcCatchUp(eng, self.today, 5, grace_seconds=12)
        partial = self.official[21]
        cu.schedule(SYM, partial.at)
        eng.process_candle(SYM, Candle(partial.at, partial.open, partial.high, partial.low, partial.close,
                                       partial.volume // 3))     # first live bar: counted from its first tick
        self.assertIsNone(self.rvol(eng))                    # incomplete: withheld, not understated
        ad = self.adapter()
        self.assertFalse(cu.run_one(ad, partial.at + timedelta(minutes=5, seconds=5)))   # bar not closed + grace
        self.assertTrue(cu.run_one(ad, partial.at + timedelta(minutes=5, seconds=70)))
        self.assertFalse(cu.run_one(ad, partial.at + timedelta(minutes=6)))              # served once
        self.assertEqual(ad.calls, 1)
        for c in self.official[22:30]:
            eng.process_candle(SYM, c)
        self.assertEqual(self.rvol(eng), want)

    def test_a_transient_failure_is_retried_with_backoff_and_rvol_stays_blank_meanwhile(self):
        from radar.fyers import ApiError
        from radar.service import SmcCatchUp
        eng = self.engine()
        eng.process_candle(SYM, self.official[0])
        cu = SmcCatchUp(eng, self.today, 5)
        t = self.official[21].at
        cu.schedule(SYM, t)
        eng.process_candle(SYM, self.official[21])
        ad = self.adapter(fail=(ApiError('FYERS history (-99): provider'),))
        now = t + timedelta(minutes=6)
        self.assertTrue(cu.run_one(ad, now))                 # failed: re-queued
        self.assertIsNone(self.rvol(eng))
        self.assertFalse(cu.run_one(ad, now + timedelta(seconds=5)))      # back-off
        self.assertTrue(cu.run_one(ad, now + timedelta(seconds=31)))      # retried, succeeded
        self.assertEqual(self.rvol(eng), hand_cum(self.prior[-10:], self.official[:22]))

    def test_rate_limit_propagates_and_requeues(self):
        from radar.fyers import ApiRateLimitError
        from radar.service import SmcCatchUp
        cu = SmcCatchUp(self.engine(), self.today, 5)
        cu.schedule(SYM, self.official[21].at)
        with self.assertRaises(ApiRateLimitError):
            cu.run_one(self.adapter(fail=(ApiRateLimitError('429'),)), self.official[21].at + timedelta(minutes=6))
        self.assertIn(SYM, cu.pending)

    def test_the_daily_cap_survives_a_restart(self):
        from radar.service import SmcCatchUp
        from radar.fyers import ApiError
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cu.json'
            t = market_dt(self.today, '10:00')
            for _restart in range(3):
                eng = self.engine()
                cu = SmcCatchUp(eng, self.today, 5, max_per_symbol=2, state_path=path)
                cu.schedule(SYM, t)
                for k in range(3):
                    cu.run_one(self.adapter(fail=(ApiError('x'),) * 9), t + timedelta(minutes=10 + k))
            self.assertEqual(cu.fetches[SYM], 2)                 # never more than 2 requests that day
            self.assertIsNone(self.rvol(eng))                    # blank, not low

    def test_no_request_when_nothing_is_missing(self):
        from radar.service import smc_needs_catchup
        eng = self.engine()
        for c in self.official[:22]:
            eng.process_candle(SYM, c)                           # a resume replayed every bar to 11:00
        at_boundary = self.official[22].at + timedelta(seconds=1)
        self.assertFalse(smc_needs_catchup(eng, SYM, at_boundary, 5))
        self.assertTrue(smc_needs_catchup(eng, SYM, at_boundary + timedelta(seconds=40), 5))   # bar seen partly
        gap = self.engine()
        gap.process_candle(SYM, self.official[0])
        self.assertTrue(smc_needs_catchup(gap, SYM, at_boundary, 5))


class CatchUpNeverDelaysTheLoopTests(unittest.TestCase):
    """Restart at 09:16: every opening-range anchor is fetched before any SMC catch-up request."""

    def test_anchors_first(self):
        from radar import service
        from radar.service import SmcCatchUp
        day = date(2026, 12, 17)
        syms = [f'NSE:S{i}-EQ' for i in range(12)]
        cfg = dict(load_config(), use_one_minute_candles=False)
        info = [Instrument(symbol=s) for s in syms]
        eng = RadarEngine(info, cfg, day, mode='SIM')
        smc = SMCEngine(info, cfg)
        cu = SmcCatchUp(smc, day, 5, grace_seconds=12)
        for s in syms:
            cu.schedule(s, market_dt(day, '09:15'))
        bars = {s: day_bars(day) for s in syms}
        clock = {'now': market_dt(day, '09:16')}
        order = []

        class Stop(Exception):
            pass

        class Adapter:
            class limit:
                daily, per_day = 0, 4500

            def history(_, symbol, res, frm, to):
                import inspect
                order.append(('catchup' if any(f.function == 'run_one' for f in inspect.stack()) else 'loop',
                              bool(eng.states[symbol].opening)))
                clock['now'] += timedelta(seconds=2.5)
                return [c for c in bars[symbol] if c.at + timedelta(minutes=5, seconds=12) <= clock['now']]

        class Journal:
            def candle(self, *a): pass

            def anchor(self, *a): pass

        def sleep(sec):
            clock['now'] += timedelta(seconds=sec)
            if clock['now'] >= market_dt(day, '09:30'):
                raise Stop()
        with mock.patch.object(service, 'now_ist', side_effect=lambda: clock['now']), \
                mock.patch.object(service.time, 'sleep', sleep), \
                mock.patch.object(service.time, 'monotonic', lambda: clock['now'].timestamp()):
            try:
                service.reconcile_history(Adapter(), eng, Journal(), '', None, cu)
            except Stop:
                pass
        self.assertTrue(all(eng.states[s].opening for s in syms))
        catchups = [i for i, (who, _a) in enumerate(order) if who == 'catchup']
        anchor_requests = [i for i, (who, anchored) in enumerate(order) if who == 'loop' and not anchored]
        self.assertEqual(len(catchups), len(syms))
        self.assertLess(max(anchor_requests), min(catchups))
        self.assertEqual(cu.pending, {})


class ReplayLookbackTests(unittest.TestCase):
    def test_state_replay_uses_the_owners_lookback(self):
        from server import fidelity_state
        with mock.patch.object(fidelity_state, 'owner_rvol_length', return_value=5), \
                mock.patch('radar.service.topup_smc_seed', return_value=(0, 0)), \
                tempfile.TemporaryDirectory() as tmp:
            eng, smc, _notes = fidelity_state.build_engines('2026-12-17', 'u7', tmp,
                                                            dict(load_config(), rvol_length=10))
        self.assertEqual(eng.rvol_cfg.length, 5)


class OrbCumulativeCompletenessTests(unittest.TestCase):
    def test_orb_cumulative_is_none_while_bars_are_missing(self):
        days = weekdays(date(2026, 12, 1), 11)
        today = days[-1]
        cfg = dict(load_config(), use_one_minute_candles=False, rvol_length=10, orb_rvol_mode='cumulative')
        eng = RadarEngine([Instrument(symbol=SYM)], cfg, today, mode='SIM')
        eng.set_baseline(SYM, R.build_baseline([c for d in days[:-1] for c in day_bars(d)], today, 10))
        bars = day_bars(today)
        st = eng.states[SYM]
        st.completed = {int(c.at.timestamp()): c for c in [bars[0]] + bars[20:24]}       # restart at ~11:00
        self.assertIsNone(eng._rvol(st, bars[23]))
        st.completed = {int(c.at.timestamp()): c for c in bars[:24]}
        self.assertEqual(eng._rvol(st, bars[23]), hand_cum([day_bars(d) for d in days[:-1]], bars[:24]))


class SmcSeedTests(unittest.TestCase):
    def test_todays_bar_never_enters_the_prior_session_seed(self):
        from radar import service
        today = date(2026, 12, 17)
        prior = [c for d in (date(2026, 12, 15), date(2026, 12, 16)) for c in day_bars(d)]
        partial_0915 = Candle(market_dt(today, '09:15'), 100, 101, 99, 100, 1234)

        class Adapter:
            def history(s, *a):
                return prior + [partial_0915]

        class Eng:
            def __init__(self):
                self.states, self.loaded = {SYM: object()}, {}

            def load_historical_candles(self, symbol, candles):
                self.loaded[symbol] = candles
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(service, 'ROOT', Path(tmp)):
            (Path(tmp) / 'data').mkdir()
            eng = Eng()
            service.load_smc_history(Adapter(), eng, today, dict(load_config(), use_one_minute_candles=False))
            self.assertTrue(eng.loaded[SYM])
            self.assertTrue(all(c.at.date() < today for c in eng.loaded[SYM]))
            eng2 = Eng()                                      # and from the cache it wrote
            service.load_smc_history(Adapter(), eng2, today, dict(load_config(), use_one_minute_candles=False))
            self.assertTrue(all(c.at.date() < today for c in eng2.loaded[SYM]))


class OrbDisplayedRvolTests(unittest.TestCase):
    def test_an_older_official_bar_does_not_replace_the_latest_bars_rvol(self):
        days = weekdays(date(2026, 12, 1), 11)
        today = days[-1]
        cfg = dict(load_config(), use_one_minute_candles=False, rvol_length=10, orb_rvol_mode='per_bar')
        eng = RadarEngine([Instrument(symbol=SYM)], cfg, today, mode='SIM')
        eng.set_baseline(SYM, R.build_baseline([c for d in days[:-1] for c in day_bars(d)], today, 10))
        bars = day_bars(today)
        late = timedelta(minutes=5, seconds=15)
        for c in bars[:12]:
            if c is bars[10]:
                continue                                         # 10:05 missed live
            eng.ingest_closed_bar(SYM, c, observed_at=c.at + late)
        st = eng.states[SYM]
        latest = st.rvol
        self.assertEqual(latest, R.rvol_runtime(eng.rvol_cfg, eng.baselines[SYM], slot='10:10',
                                                bar_volume=bars[11].volume, today_cum=0))
        big = Candle(bars[10].at, bars[10].open, bars[10].high, bars[10].low, bars[10].close, 10 ** 7)
        st.provisional_ts.add(int(big.at.timestamp())); st.gap_ts.add(int(big.at.timestamp()))   # a gap bar
        eng.ingest_closed_bar(SYM, big, observed_at=bars[11].at + late)
        self.assertEqual(st.rvol, latest)


if __name__ == '__main__':
    unittest.main()
