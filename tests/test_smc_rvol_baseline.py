"""SMC radar relative volume (confluence['rvol_cum']) was always empty in live.

The SMC engine keeps 150 five-minute candles per stock (about two sessions) but the RVOL baseline needs
several COMPLETE prior sessions, so rvol_from_candles over that buffer returned None. The engine now keeps
each session's volumes in compact form (state.vol_sessions), taken from the full history BEFORE the trim
and at each new session, and the confluence stack computes RVOL from that + today's bars."""
import unittest
from datetime import datetime, timedelta

from radar.confluence_stack import compute_confluence_stack
from radar.models import Candle, Instrument
from radar.rvol import RvolConfig, rvol_from_candles, rvol_from_sessions, absorb_sessions
from radar.smc_engine import SMCEngine
from radar.utils import IST

SYM = 'NSE:X-EQ'
DAYS = [datetime(2026, 12, d, 9, 15, tzinfo=IST) for d in (7, 8, 9, 10, 11, 14, 15)]   # Mon-Fri, Mon, Tue
CFG = {'rvol_length': 3, 'smc_rvol_mode': 'cumulative'}
RCFG = RvolConfig.from_config(CFG, mode='cumulative')


def session(day, vol, bars=75, start=0):
    out = []
    for i in range(start, bars):
        px = 100.0 + (i % 7) * 0.3
        out.append(Candle(day + timedelta(minutes=5 * i), px, px + 0.5, px - 0.5, px + 0.1, vol + i))
    return out


def rvol_of(engine):
    st = engine.states[SYM]
    return (compute_confluence_stack(st, 'LONG', rvol_cfg=RCFG) or {}).get('rvol_cum')


class SmcRvolBaselineTest(unittest.TestCase):
    def engine(self):
        return SMCEngine([Instrument(symbol=SYM)], dict(CFG))

    def test_rvol_survives_the_trim_to_150_candles(self):
        history = [c for d in DAYS[:4] for c in session(d, 1000)] + session(DAYS[4], 2000, bars=20)
        eng = self.engine()
        eng.load_historical_candles(SYM, history)                      # 4 prior sessions + today = length + 2
        st = eng.states[SYM]
        self.assertEqual(len(st.candles), 150)
        self.assertIsNone(rvol_from_candles(RCFG, st.candles))         # the old way: nothing from the short buffer
        got = rvol_of(eng)
        self.assertIsNotNone(got)
        self.assertEqual(got, rvol_from_candles(RCFG, history))        # same number as the full history gives
        today_cum = sum(2000 + i for i in range(20)); base_cum = sum(1000 + i for i in range(20))
        self.assertEqual(got, round(today_cum / base_cum, 4))
        self.assertLessEqual(len(st.vol_sessions), RCFG.length + 1)    # only what the baseline needs is kept
        # every later live bar keeps it right, and the baseline is built once, not per tick
        base = st.rvol_cache['baseline']
        for c in session(DAYS[4], 2000, bars=30, start=20):
            eng.process_candle(SYM, c)
        self.assertEqual(rvol_of(eng), rvol_from_candles(RCFG, history + session(DAYS[4], 2000, bars=30, start=20)))
        self.assertIs(st.rvol_cache['baseline'], base)

    def test_too_few_sessions_gives_none(self):
        eng = self.engine()
        eng.load_historical_candles(SYM, session(DAYS[0], 1000) + session(DAYS[1], 2000, bars=40))   # one prior session
        self.assertIsNone(rvol_of(eng))
        eng = self.engine()
        eng.load_historical_candles(SYM, session(DAYS[1], 2000, bars=40))                           # none at all
        self.assertIsNone(rvol_of(eng))

    def test_two_prior_sessions_are_enough_even_if_the_lookback_asks_for_more(self):
        history = session(DAYS[0], 1000) + session(DAYS[1], 1000) + session(DAYS[2], 3000, bars=10)
        eng = self.engine()
        eng.load_historical_candles(SYM, history)
        self.assertEqual(rvol_of(eng), rvol_from_candles(RCFG, history))
        self.assertIsNotNone(rvol_of(eng))

    def test_a_new_session_refreshes_the_baseline(self):
        prior = [c for d in DAYS[:4] for c in session(d, 1000)]
        eng = self.engine()
        eng.load_historical_candles(SYM, prior)                        # morning seed: prior sessions only
        day5 = session(DAYS[4], 2000)
        for c in day5:
            eng.process_candle(SYM, c)
        self.assertEqual(rvol_of(eng), rvol_from_candles(RCFG, prior + day5))
        key5 = eng.states[SYM].rvol_cache['key']
        first6 = session(DAYS[5], 3000, bars=1)
        eng.process_candle(SYM, first6[0])                             # next session: day 5 joins the baseline
        got = rvol_of(eng)
        self.assertEqual(got, round(3000 / ((1000 + 1000 + 2000) / 3), 4))      # lookback 3: days 3, 4 and 5
        self.assertEqual(got, rvol_from_candles(RCFG, prior + day5 + first6))
        self.assertNotEqual(eng.states[SYM].rvol_cache['key'], key5)
        self.assertLessEqual(len(eng.states[SYM].vol_sessions), RCFG.length + 1)

    def test_a_mid_session_restart_rebuilds_it_and_a_trimmed_reload_does_not_degrade_it(self):
        prior = [c for d in DAYS[:4] for c in session(d, 1000)]
        today = session(DAYS[4], 2000, bars=30)
        eng = self.engine()
        eng.load_historical_candles(SYM, prior)                        # warm-up seed from the history cache
        st = eng.states[SYM]
        # the restart helpers re-load the TRIMMED buffer merged with today's restored bars
        eng.load_historical_candles(SYM, list(st.candles) + today)
        self.assertEqual(rvol_of(eng), rvol_from_candles(RCFG, prior + today))
        eng.load_historical_candles(SYM, list(st.candles))             # again: the oldest day is now cut at the front
        self.assertEqual(rvol_of(eng), rvol_from_candles(RCFG, prior + today))

    def test_a_session_cut_off_at_the_front_is_never_a_baseline_session(self):
        store = {}
        cut = session(DAYS[0], 1000, start=40) + session(DAYS[1], 1000) + session(DAYS[2], 1000, bars=5)
        absorb_sessions(store, cut, keep=4)
        self.assertEqual(sorted(d.day for d in store), [8, 9])         # day 7 started at 12:35: left out
        self.assertIsNone(rvol_from_sessions(RCFG, store, {}, session(DAYS[2], 1000, bars=5)))    # one whole session only
        late = {}
        absorb_sessions(late, session(DAYS[0], 1000, start=40), keep=4, open_minute=9 * 60 + 15)
        self.assertEqual(late, {})                                     # a late live-only start is not a session either

    def test_todays_bars_missing_the_open_give_none_not_an_understated_figure(self):
        store = {}
        absorb_sessions(store, [c for d in DAYS[:3] for c in session(d, 1000)], keep=4)
        late_today = session(DAYS[3], 1000, bars=30, start=10)
        self.assertIsNone(rvol_from_sessions(RCFG, store, {}, late_today, buffer_starts_today=True))
        self.assertIsNotNone(rvol_from_sessions(RCFG, store, {}, session(DAYS[3], 1000, bars=30), buffer_starts_today=True))

    def test_a_broken_store_never_breaks_the_stack(self):
        eng = self.engine()
        eng.load_historical_candles(SYM, [c for d in DAYS[:3] for c in session(d, 1000)])
        st = eng.states[SYM]
        st.vol_sessions = {'bad': None}; st.rvol_cache.clear()
        stack = compute_confluence_stack(st, 'LONG', rvol_cfg=RCFG)
        self.assertIsNone(stack['rvol_cum']); self.assertIsNotNone(stack['rsi'])
        eng.process_candle(SYM, session(DAYS[3], 1000, bars=1)[0])      # the engine loop goes on
        self.assertEqual(st.candles[-1].at, DAYS[3])


if __name__ == '__main__':
    unittest.main()
