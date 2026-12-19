"""Resume after a restart (radar/resume.py): re-running the session's ticks and official candles must put
the engine exactly where the live service had it, and carrying on from there must be indistinguishable
from never having stopped.

The reference here is an independent, deliberately plain model of the live service - a loop over the
seconds of the session that does what the service's threads do (bar-close timer, websocket ticks, official
candles as they arrive). `resume_session` is a different implementation of the same thing (driven by the
tick log, not a clock), so agreement between the two is meaningful."""
import csv
import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from radar.aggregator import LiveCandleBuilder
from radar.engine import RadarEngine
from radar.models import Candle, Instrument, Tick
from radar.resume import OLD_BAR_SECONDS, read_journal_candles, resume_session
from radar.utils import IST, load_config, market_dt

DAY = date(2026, 11, 5)
SYMS = ['NSE:AAA-EQ', 'NSE:BBB-EQ', 'NSE:CCC-EQ']
CFG = dict(load_config(), use_one_minute_candles=False, rvol_mode='per_bar', orb_rvol_mode='per_bar',
           use_level_engine=False, orb_stop_beyond_liquidity=False,
           rvol_thresholds={'per_bar': {'watch': 1.0, 'ready': 1.25, 'confirm': 1.5},
                            'cumulative': {'watch': 1.0, 'ready': 1.1, 'confirm': 1.2}})
GRACE = float(CFG.get('history_confirmation_grace_seconds', 12))
OPEN = market_dt(DAY, '09:15')
SLOTS = [(OPEN + timedelta(minutes=5 * i)).strftime('%H:%M') for i in range(40)]


class Journal:
    def __init__(self, root):
        self.day = DAY
        self.candles_path = Path(root) / 'candles.csv'
        self.events_path = Path(root) / 'signals.csv'
        self.bar_ids, self.anchor_ids = set(), set()


def make_session(seed, minutes=75):
    """A synthetic morning: ticks (whole seconds, as the tick log stores them) for three stocks that wander
    around their opening range on uneven volume, and the official candle for every bar - close to the
    tick-built one but not identical - arriving anywhere from promptly to over an hour late."""
    rng = random.Random(seed)
    ticks, cum, px = [], {s: 0 for s in SYMS}, {s: 100.0 + 3 * i for i, s in enumerate(SYMS)}
    for sec in range(minutes * 60):
        t = OPEN + timedelta(seconds=sec)
        burst = 6 if rng.random() < 0.02 else 1
        for s in ([SYMS[0]] + [x for x in SYMS[1:] if rng.random() < 0.45]):     # AAA ticks every second
            px[s] = round(max(90.0, px[s] + rng.uniform(-0.06, 0.065) * burst), 2)
            cum[s] += rng.choice([5, 20, 60, 400]) * burst
            ticks.append(Tick(s, px[s], t, daily_volume=cum[s]))
    # official candles: build from the ticks, then nudge
    bars = {}
    for tk in ticks:
        k = (tk.symbol, OPEN + timedelta(minutes=5 * int((tk.time - OPEN).total_seconds() // 300)))
        b = bars.get(k)
        if b is None:
            bars[k] = [tk.price, tk.price, tk.price, tk.price, tk.daily_volume, tk.daily_volume]
        else:
            b[1] = max(b[1], tk.price); b[2] = min(b[2], tk.price); b[3] = tk.price; b[5] = tk.daily_volume
    officials, prev_cum = [], {}
    for (s, at) in sorted(bars, key=lambda k: (k[1], k[0])):
        o, h, l, c, _, cum_end = bars[(s, at)]
        vol = cum_end - prev_cum.get(s, 0); prev_cum[s] = cum_end
        if at + timedelta(minutes=5) > OPEN + timedelta(minutes=minutes):
            continue                                                  # the bar still in progress at the end
        if rng.random() < 0.5:
            c = round(c + rng.uniform(-0.08, 0.08), 2)
        h, l = round(max(h, c) + rng.choice([0, 0, 0.05]), 2), round(min(l, c) - rng.choice([0, 0, 0.05]), 2)
        lag = rng.choice([14, 20, 45, 90, 200, 400, 1500, 4000])
        if at == OPEN:
            lag = rng.choice([13, 14, 20, 40])                         # the opening range arrives promptly
        if rng.random() < 0.12 and at != OPEN:
            continue                                                  # some bars are never fetched at all
        officials.append((at + timedelta(minutes=5, seconds=lag + 0.5), s, Candle(at, o, h, l, c, int(vol))))
    return ticks, sorted(officials, key=lambda x: (x[0], x[1]))


def new_engine():
    info = [Instrument(s, 'X', median_turnover_cr=150, daily_atr_pct=1.5, previous_close=100 + 3 * i,
                       resistance=[100 + 3 * i + 4.0], support=[100 + 3 * i - 4.0]) for i, s in enumerate(SYMS)]
    e = RadarEngine(info, CFG, DAY)
    for s in SYMS:
        e.set_baseline(s, {k: 3000 for k in SLOTS})
    return e


def write_inputs(root, ticks, officials):
    d = Path(root) / 'ticks'; d.mkdir(parents=True, exist_ok=True)
    with (d / f'{DAY}.ndjson').open('w') as f:
        for t in ticks:
            f.write(json.dumps({'s': t.symbol, 't': int(t.time.timestamp()), 'p': t.price, 'v': t.daily_volume,
                                'a': 0, 'b': 0, 'k': 0}) + '\n')
    j = Journal(root)
    with j.candles_path.open('w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['bar_start_ist', 'symbol', 'open', 'high', 'low', 'close', 'volume', 'ingested_at_ist'])
        for ing, s, c in officials:                                    # the journal is written in arrival order
            w.writerow([c.at.isoformat(), s, c.open, c.high, c.low, c.close, c.volume, ing.isoformat()])
    return j


def live_service(engine, builder, ticks, officials, start, end):
    """The plain model of the live service between two moments (inclusive of `end`'s second)."""
    delta = timedelta(minutes=engine.bar_minutes)
    or_end = OPEN + timedelta(minutes=engine.or_minutes)
    clock = {}
    builder.on_bar = lambda sym, c: engine.ingest_live_bar(sym, c, observed_at=clock['now'])
    by_sec = {}
    for t in ticks:
        by_sec.setdefault(t.time, []).append(t)
    pending = [x for x in officials if start < x[0] <= end + timedelta(seconds=1)]
    sec = start.replace(microsecond=0)
    if sec <= start:
        sec += timedelta(seconds=1)
    while sec <= end:
        clock['now'] = sec
        builder.flush_completed(sec, grace_seconds=GRACE)               # the one-second bar-close timer
        for t in by_sec.get(sec, []):                                   # websocket ticks
            engine.update_tick(t, received_at=sec)
            builder.add_tick(t)
        while pending and pending[0][0] < sec + timedelta(seconds=1):   # official candles, as they arrive
            ing, s, c = pending.pop(0)
            if ing > end:
                break
            clock['now'] = ing
            ts = int(c.at.timestamp())
            if (c.at + delta < ing - timedelta(seconds=OLD_BAR_SECONDS)
                    and not (OPEN <= c.at < or_end) and not engine.is_provisional(s, ts)):
                engine.states[s].completed.setdefault(ts, c)
            else:
                engine.ingest_closed_bar(s, c, observed_at=ing)
        sec += timedelta(seconds=1)


def fingerprint(engine, builder=None):
    out = {}
    for s, st in engine.states.items():
        op = st.opening
        out[s] = (st.state, st.side, st.confirmed_side, st.entry, st.stop, st.target, st.score,
                  (op.high, op.low) if op else None, st.confirmed_at, st.last_signal_time,
                  st.confirm_provisional, st.retest_provisional, st.retest_withdrawn,
                  round(st.rvol, 6) if st.rvol is not None else None,
                  round(st.vwap, 6) if st.vwap else None,
                  sorted((k, c.open, c.high, c.low, c.close, c.volume) for k, c in st.completed.items()),
                  sorted(st.provisional_ts), st.last_tick.price if st.last_tick else None,
                  [(e.state, e.time, e.symbol) for e in engine.events if e.symbol == s
                   and e.state in ('CONFIRMED', 'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED',
                                   'RETEST_WITHDRAWN')])
    if builder is not None:
        out['_builder'] = (sorted((s, p.start, p.open, p.high, p.low, p.close, p.last_cum_vol)
                                  for s, p in builder._partial.items()), sorted(builder._prev_cum.items()))
    return out


class ResumeMatchesLiveTest(unittest.TestCase):
    def _check(self, seed, stop_minutes):
        ticks, officials = make_session(seed)
        end = OPEN + timedelta(minutes=75) - timedelta(seconds=1)
        stop = OPEN + timedelta(minutes=stop_minutes, seconds=random.Random(seed).randrange(60))
        # the live service, never interrupted - and its state at the moment of the "restart"
        ref, ref_b = new_engine(), LiveCandleBuilder(5)
        live_service(ref, ref_b, ticks, officials, OPEN - timedelta(seconds=1), stop)
        at_stop = fingerprint(ref, ref_b)
        live_service(ref, ref_b, ticks, officials, stop, end)
        whole = fingerprint(ref, ref_b)
        # a restart at `stop`: resume from disk, then the live service carries on with the same builder
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= stop], [o for o in officials if o[0] <= stop])
            eng, b = new_engine(), LiveCandleBuilder(5)
            announced = []
            eng.on_signal = announced.append
            stats = resume_session(eng, None, j, root, stop, b, CFG)
            where = f'seed {seed}, restart at {stop.time()}'
            self.assertEqual(announced, [], where)                      # replaying announces nothing
            self.assertEqual(fingerprint(eng, b), at_stop, where)       # exactly where live was
            self.assertGreater(stats['ticks'], 0)
            live_service(eng, b, ticks, officials, stop, end)
            self.assertEqual(fingerprint(eng, b), whole, where + ' (after carrying on)')
        return whole

    def test_resume_at_any_moment_equals_never_stopping(self):
        seen = set()
        for seed in range(24):
            for stop in (7, 23, 41, 66):
                whole = self._check(seed, stop)
                seen |= {v[0] for k, v in whole.items() if k != '_builder'}
                seen |= {e[0] for k, v in whole.items() if k != '_builder' for e in v[-1]}
        # the sessions must really exercise breakouts and their outcomes, or the test proves nothing
        self.assertTrue({'CONFIRMED'} <= seen, seen)
        self.assertTrue(seen & {'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED'}, seen)


class CarryOnTest(unittest.TestCase):
    def test_carrying_on_with_start_after_equals_one_uninterrupted_replay(self):
        # resume to a moment, then let the same function carry on from there: same as one run to the end
        for seed in range(6):
            ticks, officials = make_session(seed)
            mid, end = OPEN + timedelta(minutes=37, seconds=11), OPEN + timedelta(minutes=74)
            with tempfile.TemporaryDirectory() as root:
                j = write_inputs(root, [t for t in ticks if t.time <= end], [o for o in officials if o[0] <= end])
                one, b1 = new_engine(), LiveCandleBuilder(5)
                resume_session(one, None, j, root, end, b1, CFG)
                two, b2 = new_engine(), LiveCandleBuilder(5)
                resume_session(two, None, j, root, mid, b2, CFG)
                resume_session(two, None, j, root, end, b2, CFG, start_after=mid,
                               officials=[o for o in officials if o[0] <= end])
                self.assertEqual(fingerprint(two, b2), fingerprint(one, b1), f'seed {seed}')


class ResumeDetailsTest(unittest.TestCase):
    def test_signals_keep_their_own_time_and_are_not_announced(self):
        ticks, officials = make_session(3)
        stop = OPEN + timedelta(minutes=70)
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= stop], [o for o in officials if o[0] <= stop])
            eng, b = new_engine(), LiveCandleBuilder(5)
            sent = []
            eng.on_signal = sent.append
            resume_session(eng, None, j, root, stop, b, CFG)
            self.assertEqual(sent, [])
            self.assertIs(eng.on_signal.__self__, sent)                 # the live announcer is back in place
            for st in eng.states.values():
                if st.last_signal_time is not None:
                    self.assertEqual(st.state_changed_at, st.last_signal_time)
                    self.assertLessEqual(st.last_signal_time, stop)

    def test_opening_range_comes_from_the_official_candle_not_from_ticks(self):
        ticks, officials = make_session(5)
        stop = OPEN + timedelta(minutes=30)
        officials = [(ing, s, Candle(c.at, c.open, c.high + 1.0, c.low - 1.0, c.close, c.volume) if c.at == OPEN else c)
                     for ing, s, c in officials]                         # official range much wider than the ticks'
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= stop], [o for o in officials if o[0] <= stop])
            eng, b = new_engine(), LiveCandleBuilder(5)
            resume_session(eng, None, j, root, stop, b, CFG)
            for ing, s, c in officials:
                if c.at == OPEN:
                    self.assertEqual((eng.states[s].opening.high, eng.states[s].opening.low), (c.high, c.low))

    def test_a_stock_whose_opening_range_never_arrived_is_left_for_the_live_loop(self):
        ticks, officials = make_session(6)
        stop = OPEN + timedelta(minutes=30)
        officials = [o for o in officials if not (o[1] == SYMS[1] and o[2].at == OPEN)]
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= stop], [o for o in officials if o[0] <= stop])
            eng, b = new_engine(), LiveCandleBuilder(5)
            resume_session(eng, None, j, root, stop, b, CFG)
            self.assertIsNone(eng.states[SYMS[1]].opening)               # no range invented from ticks
            self.assertIsNotNone(eng.states[SYMS[0]].opening)

    def test_journal_without_arrival_times_and_rows_longer_than_the_header(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / 'c.csv'
            at = OPEN + timedelta(minutes=5)
            late = (at + timedelta(minutes=47)).isoformat()
            p.write_text('bar_start_ist,symbol,open,high,low,close,volume\n'                    # an older header
                         f'{OPEN.isoformat()},{SYMS[0]},100,101,99,100.5,5000\n'                # no arrival time
                         f'{at.isoformat()},{SYMS[0]},100.5,101,100,100.8,4000,{late}\n'        # new-style row
                         f'{at.isoformat()},NSE:OTHER-EQ,1,1,1,1,1\n'                           # not our stock
                         f'{at.isoformat()},{SYMS[1]},0,1,1,1,1\n'                              # bad price
                         'garbage,row\n')
            rows = read_journal_candles(p, set(SYMS), DAY, 5, OPEN + timedelta(hours=3))
            self.assertEqual([(s, c.at) for _, s, c in rows], [(SYMS[0], OPEN), (SYMS[0], at)])
            self.assertEqual(rows[0][0], OPEN + timedelta(minutes=5, seconds=15))                # "promptly"
            self.assertEqual(rows[1][0], datetime.fromisoformat(late))
            # nothing that had not yet arrived (or not yet closed) at the moment of the restart
            self.assertEqual(len(read_journal_candles(p, set(SYMS), DAY, 5, OPEN + timedelta(minutes=30))), 1)
            self.assertEqual(read_journal_candles(Path(root) / 'missing.csv', set(SYMS), DAY, 5, at), [])

    def test_no_ticks_on_disk_is_a_clean_empty_resume(self):
        with tempfile.TemporaryDirectory() as root:
            j = Journal(root)
            eng, b = new_engine(), LiveCandleBuilder(5)
            stats = resume_session(eng, None, j, root, OPEN + timedelta(minutes=30), b, CFG)
            self.assertEqual((stats['ticks'], stats['official']), (0, 0))
            self.assertTrue(all(st.opening is None for st in eng.states.values()))


class AfterCrashTest(unittest.TestCase):
    """The real restart: the process was down between the last logged tick and `now`."""
    def _crash(self, seed, crash_minutes, gap_minutes):
        ticks, officials = make_session(seed)
        crash = OPEN + timedelta(minutes=crash_minutes, seconds=17)
        now = crash + timedelta(minutes=gap_minutes)
        # what the live service held at the moment it died
        ref, ref_b = new_engine(), LiveCandleBuilder(5)
        live_service(ref, ref_b, ticks, officials, OPEN - timedelta(seconds=1), crash)
        root = tempfile.TemporaryDirectory(); self.addCleanup(root.cleanup)
        j = write_inputs(root.name, [t for t in ticks if t.time <= crash], [o for o in officials if o[0] <= crash])
        eng, b = new_engine(), LiveCandleBuilder(5)
        stats = resume_session(eng, None, j, root.name, now, b, CFG, after_crash=True)
        return ticks, officials, crash, now, ref, ref_b, eng, stats

    def test_replay_stops_at_the_last_tick_and_never_closes_the_bar_in_progress(self):
        for seed in range(12):
            for crash_minutes, gap in ((22, 4), (38, 9), (51, 13)):
                ticks, officials, crash, now, ref, ref_b, eng, stats = self._crash(seed, crash_minutes, gap)
                where = f'seed {seed}, crash {crash.time()}, back {now.time()}'
                in_progress = int((OPEN + timedelta(minutes=5 * (crash_minutes // 5))).timestamp())
                for s, st in eng.states.items():
                    self.assertNotIn(in_progress, st.completed, where)            # no truncated bar stored
                    self.assertTrue(all(k < in_progress for k in st.completed), where)
                    # every bar it does hold is one the live service held, or one whose ticks were complete
                    live = ref.states[s].completed
                    for k, c in st.completed.items():
                        if k in live:
                            self.assertEqual((c.open, c.high, c.low, c.close, c.volume),
                                             (live[k].open, live[k].high, live[k].low, live[k].close, live[k].volume), where)
                    self.assertEqual(st.opening is None, ref.states[s].opening is None, where)
                self.assertEqual(stats['last_tick'][:19], crash.replace(microsecond=0).isoformat()[:19], where)

    def test_engine_is_where_live_was_when_it_died(self):
        # Apart from bars that had closed but were still inside the timer's grace period (emitted by the
        # resume, since nothing else ever would), the decision state is the live engine's at the crash.
        for seed in range(12):
            ticks, officials, crash, now, ref, ref_b, eng, _ = self._crash(seed, 43, 6)   # crash mid-bar, 09:58:17
            for s, st in eng.states.items():
                r = ref.states[s]
                self.assertEqual((st.state, st.side, st.confirmed_side, st.entry, st.stop, st.target, st.confirmed_at),
                                 (r.state, r.side, r.confirmed_side, r.entry, r.stop, r.target, r.confirmed_at),
                                 f'seed {seed} {s}')

    def test_gap_bars_are_left_for_reconciliation_for_every_stock_whose_setup_is_still_open(self):
        from radar.resume import _SETUP_OVER
        open_seen = over_seen = 0
        for seed in range(30):
            for crash_minutes in (18, 28, 43, 58):
                ticks, officials, crash, now, ref, ref_b, eng, stats = self._crash(seed, crash_minutes, 12)
                first = int((OPEN + timedelta(minutes=5 * (crash_minutes // 5))).timestamp())
                gap = {first, first + 300, first + 600}             # the bar in progress and the two after it
                self.assertLessEqual(datetime.fromtimestamp(first + 600, IST) + timedelta(minutes=5), now)
                for s, st in eng.states.items():
                    where = f'seed {seed}, crash {crash.time()}, {s} ({st.state})'
                    if st.opening is not None and st.state not in _SETUP_OVER:
                        open_seen += 1                               # not broken out yet, or waiting for a retest
                        self.assertTrue(gap <= st.provisional_ts, where)
                        self.assertFalse(gap & set(st.completed), where)
                        self.assertNotIn(first + 900, st.provisional_ts, where)   # a bar still open at `now`
                        self.assertTrue(eng.gap_pending(s) and eng.pending_reconcile(s), where)   # so it IS fetched
                    else:
                        over_seen += 1
                        self.assertFalse(gap & st.provisional_ts, where)
                        self.assertFalse(eng.gap_pending(s), where)
        self.assertGreater(open_seen, 0); self.assertGreater(over_seen, 0)       # both cases really occur

    def test_a_fresh_builder_after_the_gap_never_overcounts_volume(self):
        # The live feed starts a NEW candle builder after a resume. Its first bar can only under-count.
        for seed in range(8):
            ticks, officials, crash, now, ref, ref_b, eng, _ = self._crash(seed, 43, 6)
            whole, whole_b = new_engine(), LiveCandleBuilder(5)
            end = OPEN + timedelta(minutes=75) - timedelta(seconds=1)
            live_service(whole, whole_b, ticks, officials, OPEN - timedelta(seconds=1), end)
            live_service(eng, LiveCandleBuilder(5), [t for t in ticks if t.time > now], [], now, end)
            for s, st in eng.states.items():
                for k, c in st.completed.items():
                    if k in st.provisional_ts and k in whole.states[s].completed:
                        self.assertLessEqual(c.volume, whole.states[s].completed[k].volume + 400 * 6,
                                             f'seed {seed} {s} bar {datetime.fromtimestamp(k, IST).time()}')


class GapBarsAfterRestartTest(unittest.TestCase):
    """What the live engine does with the bars of the downtime, once a resume has marked them."""
    S = SYMS[0]

    def bar(self, hhmm, o, h, l, c, v=12000):
        return Candle(market_dt(DAY, hhmm), o, h, l, c, v)

    def tick(self, e, when, price):
        e.states[self.S].last_tick = Tick(self.S, price, when)

    def confirmed_then_down(self):
        """A LONG breakout confirmed at 09:30 (range high 101); the process then dies at 09:31 and is back
        at 09:42, so the 09:30 and 09:35 bars were never seen."""
        e = new_engine()
        for hhmm, vals in (('09:15', (100, 101, 99.5, 100.5, 20000)), ('09:20', (100.5, 100.9, 100.1, 100.7, 12000)),
                           ('09:25', (100.8, 101.4, 100.7, 101.3, 30000))):
            b = self.bar(hhmm, *vals)
            obs = b.at + timedelta(minutes=5, seconds=5)
            self.tick(e, obs - timedelta(seconds=3), b.close)
            e.ingest_closed_bar(self.S, b, observed_at=obs)
        st = e.states[self.S]
        self.assertEqual(st.state, 'CONFIRMED')
        from radar.resume import _mark_gap_for_reconcile
        marked = _mark_gap_for_reconcile(e, market_dt(DAY, '09:31'), market_dt(DAY, '09:42'))
        self.assertEqual(marked, 2)
        self.gap = [int(market_dt(DAY, h).timestamp()) for h in ('09:30', '09:35')]
        self.assertEqual((sorted(st.gap_ts), sorted(st.provisional_ts)), (self.gap, self.gap))
        return e, st

    def test_gap_candle_delivered_before_the_first_tick_is_deferred_not_dropped(self):
        e, st = self.confirmed_then_down()
        failed = self.bar('09:30', 101.3, 101.35, 100.5, 100.6)          # closed back inside the range
        back = market_dt(DAY, '09:42') + timedelta(seconds=2)
        e.ingest_closed_bar(self.S, failed, observed_at=back)             # last tick is from 09:30: stale
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertIn(self.gap[0], st.provisional_ts)                     # still to be judged
        self.tick(e, back + timedelta(seconds=25), 100.7)                 # the stock ticks again
        e.ingest_closed_bar(self.S, failed, observed_at=back + timedelta(seconds=28))
        self.assertEqual(st.state, 'FAILED')                              # the failed breakout is recorded

    def test_live_bar_is_not_judged_as_a_retest_while_gap_bars_are_outstanding(self):
        e, st = self.confirmed_then_down()
        live = self.bar('09:40', 101.4, 101.45, 101.0, 101.2)             # looks exactly like a retest
        obs = market_dt(DAY, '09:45') + timedelta(seconds=2)
        self.tick(e, obs - timedelta(seconds=1), 101.2)
        e.ingest_live_bar(self.S, live, observed_at=obs)
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertIn('restart gap', st.reason)
        # the gap candles arrive (oldest first); the first shows the breakout had already failed
        self.tick(e, obs + timedelta(seconds=4), 101.2)
        e.ingest_closed_bar(self.S, self.bar('09:30', 101.3, 101.35, 100.5, 100.6), observed_at=obs + timedelta(seconds=5))
        self.assertEqual(st.state, 'FAILED')
        self.assertFalse([ev for ev in e.events if ev.state == 'RETEST_READY'])

    def test_once_the_gap_is_reconciled_the_held_live_bar_is_judged_from_its_official_copy(self):
        e, st = self.confirmed_then_down()
        live = self.bar('09:40', 101.4, 101.45, 101.0, 101.2)
        obs = market_dt(DAY, '09:45') + timedelta(seconds=2)
        self.tick(e, obs - timedelta(seconds=1), 101.2)
        e.ingest_live_bar(self.S, live, observed_at=obs)                  # held
        # two bars well above the range high: neither a retest nor a failure
        for i, quiet in enumerate((self.bar('09:30', 101.5, 101.9, 101.5, 101.8), self.bar('09:35', 101.8, 101.9, 101.55, 101.6))):
            self.tick(e, obs + timedelta(seconds=3 + i), 101.2)
            e.ingest_closed_bar(self.S, quiet, observed_at=obs + timedelta(seconds=4 + i))   # nothing happened in the gap
        self.assertEqual(st.state, 'CONFIRMED')
        self.assertFalse(set(self.gap) & st.provisional_ts)
        self.tick(e, obs + timedelta(seconds=8), 101.2)
        e.ingest_closed_bar(self.S, live, observed_at=obs + timedelta(seconds=9))             # its official copy
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertTrue(st.entry and st.stop)

    def test_a_gap_slot_in_which_nothing_traded_does_not_hold_the_stock_forever(self):
        e, st = self.confirmed_then_down()
        obs = market_dt(DAY, '09:45') + timedelta(seconds=2)
        self.tick(e, obs - timedelta(seconds=1), 101.5)
        # the first official candle to arrive is NEWER than both gap slots: they are never going to come
        e.ingest_closed_bar(self.S, self.bar('09:40', 101.4, 101.7, 101.3, 101.5), observed_at=obs)
        self.assertFalse(st.gap_ts)
        self.assertFalse(set(self.gap) & st.provisional_ts)

    def test_without_a_resume_none_of_this_applies(self):
        e = new_engine()
        self.assertTrue(all(not st.gap_ts for st in e.states.values()))


class GapMarkingTest(unittest.TestCase):
    def _confirmed(self):
        g = GapBarsAfterRestartTest()
        e = new_engine()
        for hhmm, vals in (('09:15', (100, 101, 99.5, 100.5, 20000)), ('09:20', (100.5, 100.9, 100.1, 100.7, 12000)),
                           ('09:25', (100.8, 101.4, 100.7, 101.3, 30000))):
            b = g.bar(hhmm, *vals); obs = b.at + timedelta(minutes=5, seconds=5)
            g.tick(e, obs - timedelta(seconds=3), b.close)
            e.ingest_closed_bar(g.S, b, observed_at=obs)
        self.assertEqual(e.states[g.S].state, 'CONFIRMED')
        return e, e.states[g.S]

    def ts(self, hhmm):
        return int(market_dt(DAY, hhmm).timestamp())

    def test_bars_that_close_while_the_replay_runs_and_the_open_bar_are_gap_bars_too(self):
        from radar.resume import _mark_gap_for_reconcile
        e, st = self._confirmed()
        crash, replay_started, feed_up = market_dt(DAY, '09:41'), market_dt(DAY, '09:47'), market_dt(DAY, '09:51')
        self.assertEqual(_mark_gap_for_reconcile(e, crash, replay_started), 1)       # inside the replay: 09:40 only
        self.assertEqual(sorted(st.gap_ts), [self.ts('09:40')])
        # after the replay, on the real clock: 09:45 (closed at 09:50, during the replay) and 09:50 (open now)
        self.assertEqual(_mark_gap_for_reconcile(e, crash, feed_up, include_open=True), 2)
        self.assertEqual(sorted(st.gap_ts), [self.ts('09:40'), self.ts('09:45'), self.ts('09:50')])
        self.assertEqual(_mark_gap_for_reconcile(e, crash, feed_up, include_open=True), 0)   # idempotent
        # the 09:45 bar closed back inside the range while the replay ran; its candle arrives before any tick
        g = GapBarsAfterRestartTest()
        failed = g.bar('09:45', 101.3, 101.35, 100.4, 100.5)
        e.ingest_closed_bar(g.S, failed, observed_at=feed_up + timedelta(seconds=2))
        self.assertEqual(st.state, 'CONFIRMED')                                      # deferred, not forgotten
        g.tick(e, feed_up + timedelta(seconds=30), 100.6)
        e.ingest_closed_bar(g.S, g.bar('09:40', 101.3, 101.8, 101.5, 101.7), observed_at=feed_up + timedelta(seconds=31))
        e.ingest_closed_bar(g.S, failed, observed_at=feed_up + timedelta(seconds=31))
        self.assertEqual(st.state, 'FAILED')

    def test_a_breakout_that_happened_during_the_downtime_is_caught_up_and_its_retest_is_tradeable(self):
        # The stock had NOT broken out when the scanner died at 09:26. It broke out on the 09:25 bar, during
        # the downtime. Back at 09:37: the official candles of the gap confirm the breakout (no trade on a
        # breakout), and the live retest that follows is a normal, tradeable signal.
        from radar.resume import _mark_gap_for_reconcile
        g = GapBarsAfterRestartTest()
        e = new_engine()
        for hhmm, vals in (('09:15', (100, 101, 99.5, 100.5, 20000)), ('09:20', (100.5, 100.9, 100.1, 100.7, 12000))):
            b = g.bar(hhmm, *vals); obs = b.at + timedelta(minutes=5, seconds=5)
            g.tick(e, obs - timedelta(seconds=3), b.close)
            e.ingest_closed_bar(g.S, b, observed_at=obs)
        st = e.states[g.S]
        self.assertNotEqual(st.state, 'CONFIRMED')
        back = market_dt(DAY, '09:37')
        self.assertEqual(_mark_gap_for_reconcile(e, market_dt(DAY, '09:26'), back, include_open=True), 3)   # 09:25, 09:30, 09:35
        self.assertTrue(e.pending_reconcile(g.S))
        breakout = g.bar('09:25', 100.8, 101.4, 100.7, 101.3, 30000)
        # delivered before the stock's first tick since the restart: deferred, not lost
        e.ingest_closed_bar(g.S, breakout, observed_at=back + timedelta(seconds=2))
        self.assertNotEqual(st.state, 'CONFIRMED'); self.assertTrue(e.gap_pending(g.S))
        g.tick(e, back + timedelta(seconds=20), 101.5)
        e.ingest_closed_bar(g.S, breakout, observed_at=back + timedelta(seconds=22))
        self.assertEqual(st.state, 'CONFIRMED')                                   # caught up
        self.assertEqual(st.confirmed_at, market_dt(DAY, '09:30'))                # stamped with its own time
        # the next gap bar stays well above the range: neither a retest nor a failure
        e.ingest_closed_bar(g.S, g.bar('09:30', 101.5, 101.9, 101.5, 101.8), observed_at=back + timedelta(seconds=22))
        self.assertEqual(st.state, 'CONFIRMED')
        # the live feed then brings the retest
        retest = g.bar('09:35', 101.8, 101.85, 101.0, 101.2)
        obs = market_dt(DAY, '09:40') + timedelta(seconds=2)
        g.tick(e, obs - timedelta(seconds=1), 101.2)
        e.ingest_live_bar(g.S, retest, observed_at=obs)
        self.assertEqual(st.state, 'RETEST_READY')
        self.assertTrue(st.entry and st.stop)
        self.assertTrue(e.gap_pending(g.S))                                       # until its official copy is in
        g.tick(e, obs + timedelta(seconds=8), 101.2)
        e.ingest_closed_bar(g.S, retest, observed_at=obs + timedelta(seconds=9))
        self.assertEqual(st.state, 'RETEST_READY')                                # validated
        self.assertFalse(e.gap_pending(g.S))

    def test_stocks_whose_setup_is_over_are_not_marked(self):
        from radar.resume import _mark_gap_for_reconcile
        e, st = self._confirmed()
        st.state = 'FAILED'
        e.states[SYMS[1]].opening = None                                              # no opening range yet
        self.assertEqual(_mark_gap_for_reconcile(e, market_dt(DAY, '09:41'), market_dt(DAY, '09:51'), include_open=True), 0)
        self.assertFalse(e.pending_reconcile(SYMS[0]))

    def test_park_unreflected(self):
        from radar.resume import park_unreflected
        e, st = self._confirmed()
        self.assertEqual(park_unreflected(e, {SYMS[0], SYMS[1], 'NSE:UNKNOWN-EQ'}), [SYMS[1]])
        self.assertEqual(st.state, 'CONFIRMED')                                      # reconstructed: left alone
        self.assertEqual(e.states[SYMS[1]].state, 'SESSION_CONSUMED')                # on record, not reconstructed
        self.assertNotEqual(e.states[SYMS[2]].state, 'SESSION_CONSUMED')             # nothing on record: untouched
        self.assertEqual(park_unreflected(e, {SYMS[1]}), [])                         # already parked: not again


class SharedTickLogTest(unittest.TestCase):
    def test_ticks_logged_by_another_scanner_after_we_stopped_are_ignored(self):
        ticks, officials = make_session(2)
        crash = OPEN + timedelta(minutes=43, seconds=17)
        now = crash + timedelta(minutes=9)
        in_progress = int((OPEN + timedelta(minutes=40)).timestamp())
        with tempfile.TemporaryDirectory() as root:
            # the log goes on past our crash: another scanner process kept writing
            j = write_inputs(root, [t for t in ticks if t.time <= now], [o for o in officials if o[0] <= crash])
            mine, b = new_engine(), LiveCandleBuilder(5)
            stats = resume_session(mine, None, j, root, now, b, CFG, after_crash=True, ticks_until=crash)
            self.assertEqual(stats['last_tick'][:19], crash.replace(microsecond=0).isoformat()[:19])
            for st in mine.states.values():
                self.assertNotIn(in_progress, st.completed)           # our bar in progress is not closed
            # without the cut-off the same log closes that bar on the other scanner's ticks
            other, b2 = new_engine(), LiveCandleBuilder(5)
            resume_session(other, None, j, root, now, b2, CFG, after_crash=True)
            self.assertTrue(any(in_progress in st.completed for st in other.states.values()))

    def test_alive_stamp_and_archive_restore_helpers(self):
        import gzip
        import os
        from unittest.mock import patch
        from radar import service
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(service._last_alive(root, DAY, 'u1'))
            p = service._alive_path(root, DAY, 'u1'); p.parent.mkdir(parents=True)
            at = OPEN + timedelta(minutes=30)
            p.write_text(at.isoformat())
            self.assertEqual(service._last_alive(root, DAY, 'u1'), at + timedelta(seconds=5))
            self.assertIsNone(service._last_alive(root, DAY, 'u3'))
            p.write_text('garbage')
            self.assertIsNone(service._last_alive(root, DAY, 'u1'))
            # the loop writes a stamp and stops when the day is over
            times = iter([at, at, at + timedelta(days=1)])
            with patch('radar.service.now_ist', side_effect=lambda: next(times)), patch('radar.service.time.sleep'):
                service._alive_loop(root, DAY, 'u9')
            self.assertEqual(service._last_alive(root, DAY, 'u9'), at + timedelta(seconds=5))

            class Store:
                def __init__(self, objs): self.objs = objs
                def get(self, key): return self.objs.get(key)
            body = b'{"s":"X","t":1,"p":1}\n' * 1000
            dest = Path(root) / 'ticks' / f'{DAY}.ndjson'
            with patch.dict(os.environ, {'RADAR_TICKSTORE_PAR': ''}):
                service._restore_tick_file_from_archive(root, DAY)      # no archive configured: nothing
            self.assertFalse(dest.exists())
            with patch.dict(os.environ, {'RADAR_TICKSTORE_PAR': 'x'}), \
                 patch('radar.tickstore.make_object_store', return_value=Store({f'ticks/{DAY}.ndjson.gz': gzip.compress(body)})):
                service._restore_tick_file_from_archive(root, DAY)
                self.assertEqual(dest.read_bytes(), body)                # unpacked from the gzipped archive
                dest.write_bytes(b'local')                               # an existing local file is never replaced
                service._restore_tick_file_from_archive(root, DAY)
                self.assertEqual(dest.read_bytes(), b'local')
            dest.unlink()
            with patch.dict(os.environ, {'RADAR_TICKSTORE_PAR': 'x'}), \
                 patch('radar.tickstore.make_object_store', return_value=Store({f'ticks/{DAY}.ndjson': body})):
                service._restore_tick_file_from_archive(root, DAY)       # an uncompressed archive object
            self.assertEqual(dest.read_bytes(), body)


class CheckpointAndDeferralTest(unittest.TestCase):
    def test_checkpoints_see_the_state_just_before_each_moment_in_one_pass(self):
        ticks, officials = make_session(9)
        end = OPEN + timedelta(minutes=70)
        moments = [OPEN + timedelta(minutes=m, seconds=7) for m in (12, 31, 55)]
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= end], [o for o in officials if o[0] <= end])
            eng, b = new_engine(), LiveCandleBuilder(5)
            got = {}
            resume_session(eng, None, j, root, end, b, CFG,
                           checkpoints=[(m, (lambda m_: lambda at: got.__setitem__(m_, fingerprint(eng)))(m)) for m in moments])
        self.assertEqual(sorted(got), moments)
        for m in moments:
            ref, ref_b = new_engine(), LiveCandleBuilder(5)
            live_service(ref, ref_b, ticks, officials, OPEN - timedelta(seconds=1), m - timedelta(seconds=1))
            want = fingerprint(ref)
            for s in SYMS:      # decisions as the live service had them a moment before the snapshot
                self.assertEqual(got[m][s][:9], want[s][:9], f'{m.time()} {s}')

    def test_an_official_candle_that_arrives_while_the_stock_is_quiet_is_deferred_then_taken(self):
        # BBB stops ticking for two minutes around the moment its official candle arrives: the live path
        # defers the reconciliation; the resume must retry it once the stock is trading again.
        ticks, officials = make_session(4)
        quiet_from, quiet_to = OPEN + timedelta(minutes=26), OPEN + timedelta(minutes=28)
        ticks = [t for t in ticks if not (t.symbol == SYMS[1] and quiet_from <= t.time < quiet_to)]
        bar = OPEN + timedelta(minutes=20)
        officials = [o for o in officials if not (o[1] == SYMS[1] and o[2].at == bar)]
        officials.append((quiet_from + timedelta(seconds=50.5), SYMS[1], Candle(bar, 103, 103.4, 102.8, 103.2, 9000)))
        officials.sort(key=lambda x: (x[0], x[1]))
        end = OPEN + timedelta(minutes=45)
        with tempfile.TemporaryDirectory() as root:
            j = write_inputs(root, [t for t in ticks if t.time <= end], [o for o in officials if o[0] <= end])
            eng, b = new_engine(), LiveCandleBuilder(5)
            stats = resume_session(eng, None, j, root, end, b, CFG)
        ts = int(bar.timestamp())
        self.assertGreaterEqual(stats['deferred'], 1)
        self.assertNotIn(ts, eng.states[SYMS[1]].provisional_ts)                  # reconciled in the end
        self.assertEqual(eng.states[SYMS[1]].completed[ts].close, 103.2)          # with the official candle


class BootCutoverTest(unittest.TestCase):
    """radar/service.py `_resume_or_fall_back`: the wiring around the resume, and its safety nets."""
    def setUp(self):
        import os
        from unittest.mock import patch
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.ticks, self.officials = make_session(11)
        self.stop = OPEN + timedelta(minutes=50)
        self.journal = write_inputs(self.tmp.name, [t for t in self.ticks if t.time <= self.stop],
                                    [o for o in self.officials if o[0] <= self.stop])
        with self.journal.events_path.open('w', newline='') as f:        # what was really announced earlier
            w = csv.writer(f)
            w.writerow(['time_ist', 'symbol', 'side', 'status', 'score', 'last_seen_price', 'rvol', 'orb_level', 'note',
                        'entry', 'stop', 'target', 'estimated_net_rr', 'delivered_time_ist', 'detection_lag_seconds'])
            w.writerow([(OPEN + timedelta(minutes=20)).strftime('%Y-%m-%d %H:%M:%S'), SYMS[0], 'LONG', 'CONFIRMED', 65,
                        101.0, 2.0, 100.5, 'as announced live', '', '', '', '', '2026-11-05 09:35:01', 1.0])
        env = {'RADAR_TICKSTORE_DIR': self.tmp.name}
        for p in (patch.dict(os.environ, env), patch('radar.service.write_health'),
                  patch('radar.service.now_ist', return_value=self.stop + timedelta(minutes=5))):
            p.start(); self.addCleanup(p.stop)
        os.environ.pop('RADAR_TICKSTORE_PAR', None)
        from radar import service
        stamp = service._alive_path(self.tmp.name, DAY, 'u1'); stamp.parent.mkdir(parents=True)
        stamp.write_text((self.stop - timedelta(seconds=5)).isoformat())   # this scanner was alive until `stop`

    def _go(self, eng=None):
        from radar import service
        eng = eng or new_engine()
        fell_back, self.crash = service._resume_or_fall_back(eng, None, self.journal, CFG, 'u1')
        return eng, fell_back

    def _marker(self):
        from radar import service
        return service._resume_marker(self.tmp.name, DAY, 'u1')

    def test_success_resumes_the_engine_and_keeps_the_real_signal_history(self):
        eng, fell_back = self._go()
        self.assertEqual(fell_back, 0)
        self.assertTrue(all(st.opening is not None for st in eng.states.values()))
        self.assertTrue(any(st.completed for st in eng.states.values()))
        self.assertEqual([e.note for e in eng.events], ['as announced live'])   # history from the journal, not replay noise
        self.assertTrue(self.journal.bar_ids)                            # journalled candles are not written again
        self.assertTrue(self._marker().read_text().startswith('done'))
        self.assertEqual(self.crash.replace(microsecond=0), self.stop)   # when this scanner stopped
        self.assertEqual(self._go()[1], 0)                               # and a later restart may resume again

    def test_without_an_alive_stamp_the_shared_log_cannot_be_trusted_so_no_resume(self):
        from unittest.mock import patch
        from radar import service
        service._alive_path(self.tmp.name, DAY, 'u1').unlink()
        with patch('radar.resume.resume_session') as never:
            eng, fell_back = self._go()
        never.assert_not_called()
        self.assertGreater(fell_back, 0)
        self.assertIsNone(self.crash)

    def test_a_signal_on_record_that_the_replay_did_not_reconstruct_parks_the_stock(self):
        # The journal says CCC confirmed a breakout today; the replay (say it ended early) shows no trace.
        with self.journal.events_path.open('a', newline='') as f:
            csv.writer(f).writerow([(OPEN + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S'), SYMS[2], 'SHORT',
                                    'CONFIRMED', 65, 105.0, 2.0, 105.5, 'announced', '', '', '', '', '2026-11-05 09:45:01', 1.0])
        eng, fell_back = self._go()
        self.assertEqual(fell_back, 0)
        st = eng.states[SYMS[2]]
        # Either the replay rebuilt that breakout, or the stock is parked as the old restore would have:
        # never "no trace of it and free to signal again".
        self.assertTrue(st.confirmed_at is not None
                        or st.state in ('SESSION_CONSUMED', 'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED'),
                        st.state)

    def test_any_failure_falls_back_to_the_old_restore_on_a_clean_engine(self):
        from unittest.mock import patch

        def boom(engine, *a, **k):
            engine.states[SYMS[0]].state = 'CONFIRMED'                   # a half-replayed engine...
            raise RuntimeError('tick log unreadable')
        with patch('radar.resume.resume_session', side_effect=boom):
            eng, fell_back = self._go()
        self.assertGreater(fell_back, 0)                                 # the old restore's candle count
        self.assertIsNone(self.crash)
        self.assertEqual(set(eng.baselines), set(SYMS))                  # warm-up is kept
        # ...is wiped, and the old restore ran: a stock that had signalled is parked, as before this feature
        self.assertEqual(eng.states[SYMS[0]].state, 'SESSION_CONSUMED')
        self.assertFalse(eng.halted)
        self.assertTrue(self._marker().read_text().startswith('failed'))

    def test_a_resume_that_was_killed_is_not_tried_again_that_day(self):
        from unittest.mock import patch
        self._marker().parent.mkdir(parents=True, exist_ok=True)
        self._marker().write_text('started 2026-11-05T10:01:00+05:30')   # the process died mid-replay (no "done")
        with patch('radar.resume.resume_session') as never:
            eng, fell_back = self._go()
        never.assert_not_called()
        self.assertGreater(fell_back, 0)
        self.assertEqual(eng.states[SYMS[0]].state, 'SESSION_CONSUMED')

    def test_no_tick_log_yet_is_an_ordinary_start(self):
        (Path(self.tmp.name) / 'ticks' / f'{DAY}.ndjson').unlink()
        eng, fell_back = self._go()
        self.assertGreater(fell_back, 0)
        self.assertEqual(eng.states[SYMS[0]].state, 'SESSION_CONSUMED')   # the old restore's behaviour
        self.assertFalse(self._marker().exists())


class JournalAndSnapshotTest(unittest.TestCase):
    def test_candle_journal_records_when_each_candle_arrived(self):
        from unittest.mock import patch
        from radar import service
        with tempfile.TemporaryDirectory() as root, patch.object(service, 'ROOT', Path(root)):
            j = service.SessionJournal(DAY)
            when = OPEN + timedelta(minutes=47, seconds=3)
            j.candle(SYMS[0], Candle(OPEN, 100, 101, 99, 100.5, 5000), when)
            j.candle(SYMS[0], Candle(OPEN, 100, 101, 99, 100.5, 5000), when)         # the same copy again: ignored
            rows = list(csv.DictReader(j.candles_path.open()))
            self.assertEqual(len(rows), 1)
            # (a REVISED copy is appended, bounded - tests/test_journal_revisions.py)
            self.assertEqual(rows[0]['ingested_at_ist'], when.isoformat())
            got = read_journal_candles(j.candles_path, {SYMS[0]}, DAY, 5, OPEN + timedelta(hours=2))
            self.assertEqual(got[0][0], when)
            # the chart and the old restore read by column name and are unaffected
            self.assertEqual((rows[0]['bar_start_ist'], rows[0]['close'], rows[0]['volume']), (OPEN.isoformat(), '100.5', '5000'))

    def test_snapshots_are_kept_apart_per_scanner(self):
        from radar.snapshot import list_snapshots, write_snapshot
        with tempfile.TemporaryDirectory() as root:
            at = OPEN + timedelta(minutes=5)
            a = write_snapshot(root, DAY, at, {'at': at.isoformat(), 'states': {}}, 'u1')
            b = write_snapshot(root, DAY, at, {'at': at.isoformat(), 'states': {}}, 'u3')
            c = write_snapshot(root, DAY, at, {'at': at.isoformat(), 'states': {}})           # single-user app
            self.assertEqual(len({a, b, c}), 3)
            self.assertEqual(list_snapshots(root, str(DAY), 'u1'), [a])
            self.assertEqual(list_snapshots(root, str(DAY), 'u3'), [b])
            self.assertEqual(len(list_snapshots(root, str(DAY))), 3)

    def test_selection_is_archived_once_and_only_when_snapshots_are_on(self):
        import os
        from unittest.mock import patch
        from radar import service
        with tempfile.TemporaryDirectory() as root:
            sel = Path(root) / 'today100_u1.json'; sel.write_text('{"stocks": []}')
            with patch.dict(os.environ, {'RADAR_TICKSTORE_DIR': root, 'RADAR_STATE_SNAPSHOT': '0'}):
                service._archive_selection(sel, DAY, 'u1')
            dest = service.selection_archive_path(root, DAY, 'u1')
            self.assertFalse(dest.exists())
            with patch.dict(os.environ, {'RADAR_TICKSTORE_DIR': root, 'RADAR_STATE_SNAPSHOT': '1'}):
                service._archive_selection(sel, DAY, 'u1')
                sel.write_text('{"stocks": [1]}')                                    # a later restart, same day
                service._archive_selection(sel, DAY, 'u1')
                service._archive_selection(Path(root) / 'missing.json', DAY, 'u9')   # never raises
            self.assertEqual(dest.read_text(), '{"stocks": []}')                     # the morning's selection stands


if __name__ == '__main__':
    unittest.main()
