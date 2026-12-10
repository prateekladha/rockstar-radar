"""Swing momentum: the ranking rule and the paper portfolio that follows it."""
import json
import unittest
from datetime import date, timedelta

from server import swing


def days(n, start=date(2025, 1, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(dd, start, daily_pct, vol=1e6):
    rows, px = [], start
    for d in dd:
        o = px; px = px * (1 + daily_pct / 100)
        rows.append([d, o, max(o, px) * 1.001, min(o, px) * 0.999, px, vol])
    return rows


class RankTest(unittest.TestCase):
    def setUp(self):
        self.dd = days(260)
        self.bars = {swing.BENCH: series(self.dd, 20000, 0.05)}
        for i in range(120):                                        # 120 stocks: i=0 is the most traded and the strongest
            self.bars[f'NSE:S{i:03d}-EQ'] = series(self.dd, 100, 0.30 - i * 0.004, vol=1e6 * (200 - i))
        self.day = self.dd[-1]

    def test_only_the_100_most_traded_are_considered_and_ranked_by_strength(self):
        r = swing.rank(self.bars, self.day)
        syms = [x['symbol'] for x in r]
        self.assertEqual(syms[0], 'NSE:S000-EQ')
        self.assertNotIn('NSE:S110-EQ', syms)                       # outside the top 100 by traded value
        self.assertEqual([x['rank'] for x in r[:3]], [1, 2, 3])
        self.assertTrue(all(a['ret'] >= b['ret'] for a, b in zip(r, r[1:])))

    def test_a_stock_below_its_200_day_average_is_left_out(self):
        self.bars['NSE:S000-EQ'] = series(self.dd[:200], 100, 0.5, vol=1e9) + series(self.dd[200:], 270, -1.2, vol=1e9)
        self.assertNotIn('NSE:S000-EQ', [x['symbol'] for x in swing.rank(self.bars, self.day)])

    def test_no_look_ahead_ranking_as_of_an_earlier_day_ignores_later_bars(self):
        early = self.dd[-30]
        cut = {s: [r for r in rows if r[0] <= early] for s, rows in self.bars.items()}
        self.assertEqual(swing.rank(self.bars, early), swing.rank(cut, early))

    def test_market_gate_closed_means_an_empty_list(self):
        self.bars[swing.BENCH] = series(self.dd, 20000, -0.05)      # the index is falling: below its 200-day average
        ok, lst = swing.picks(self.bars, self.day)
        self.assertEqual((ok, lst), (False, []))
        ok, lst = swing.picks({**self.bars, swing.BENCH: series(self.dd, 20000, 0.05)}, self.day)
        self.assertTrue(ok); self.assertEqual(len(lst), swing.SLOTS)


class PortfolioTest(unittest.TestCase):
    def setUp(self):
        self.dd = days(300)
        self.bars = {swing.BENCH: series(self.dd, 20000, 0.05)}
        for i in range(40):
            self.bars[f'NSE:S{i:03d}-EQ'] = series(self.dd, 100, 0.30 - i * 0.004, vol=1e6 * (200 - i))

    def walk(self, pf, a, b):
        for d in self.dd[a:b]:
            pf = swing.step_portfolio(pf, self.bars, d)
        return pf

    def test_decides_on_the_close_and_buys_at_the_next_open_with_costs(self):
        pf = swing.step_portfolio(None, self.bars, self.dd[260])
        self.assertEqual(pf['holdings'], [])                        # nothing bought on the decision day
        self.assertEqual(len(pf['pending']['buy']), swing.SLOTS)
        self.assertEqual(pf['pending']['decided'], self.dd[260])
        pf = swing.step_portfolio(pf, self.bars, self.dd[261])
        self.assertEqual(len(pf['holdings']), swing.SLOTS)
        h = pf['holdings'][0]
        self.assertEqual((h['day'], h['entry']), (self.dd[261], [r for r in self.bars[h['symbol']] if r[0] == self.dd[261]][0][1]))
        spent = sum(x['qty'] * x['entry'] for x in pf['holdings'])
        self.assertAlmostEqual(swing.START_CAPITAL - pf['cash'], spent * (1 + swing.COST_PER_SIDE), places=2)
        self.assertLess(pf['curve'][-1][1], swing.START_CAPITAL * 1.01)

    def test_same_day_twice_changes_nothing(self):
        pf = self.walk(None, 260, 265)
        again = swing.step_portfolio(pf, self.bars, self.dd[264])
        self.assertEqual(json.dumps(again, sort_keys=True), json.dumps(pf, sort_keys=True))

    def test_rebalances_about_monthly_and_goes_to_cash_when_the_market_gate_closes(self):
        pf = self.walk(None, 260, 262)
        self.assertEqual(pf['since_rebalance'], 1)
        fall = series(self.dd[262:], self.bars[swing.BENCH][261][4], -1.5)
        self.bars[swing.BENCH] = self.bars[swing.BENCH][:262] + fall     # the index collapses under its average
        pf = self.walk(pf, 262, 300)
        self.assertEqual(pf['holdings'], [])                             # sold at a later rebalance
        self.assertGreater(len(pf['trades']), 0)
        self.assertAlmostEqual(pf['cash'], pf['curve'][-1][1], places=2)


class HardeningTest(unittest.TestCase):
    """The cases found in review: forming bars, unfilled orders, incomplete data, splits."""
    def setUp(self):
        self.dd = days(300)
        self.bars = {swing.BENCH: series(self.dd, 20000, 0.05)}
        for i in range(40):
            self.bars[f'NSE:S{i:03d}-EQ'] = series(self.dd, 100, 0.30 - i * 0.004, vol=1e6 * (200 - i))

    def test_a_sell_that_cannot_fill_stays_pending_and_is_filled_later(self):
        pf = swing.step_portfolio(None, self.bars, self.dd[260])
        pf = swing.step_portfolio(pf, self.bars, self.dd[261])
        victim = pf['holdings'][0]['symbol']
        pf['pending'] = {'decided': self.dd[261], 'sell': [victim], 'buy': [], 'market_ok': True}
        halted = {**self.bars, victim: [r for r in self.bars[victim] if r[0] != self.dd[262]]}   # no bar that day
        pf = swing.step_portfolio(pf, halted, self.dd[262])
        self.assertIn(victim, [h['symbol'] for h in pf['holdings']])            # still held...
        self.assertEqual(pf['pending']['sell'], [victim])                       # ...and still to be sold
        pf = swing.step_portfolio(pf, self.bars, self.dd[263])
        self.assertNotIn(victim, [h['symbol'] for h in pf['holdings']])
        self.assertIsNone(pf['pending'])

    def test_no_rebalance_is_decided_on_incomplete_data(self):
        pf = swing.step_portfolio(None, self.bars, self.dd[260])
        pf = swing.step_portfolio(pf, self.bars, self.dd[261])
        pf['since_rebalance'] = swing.REBALANCE_EVERY                            # a rebalance is due
        day = self.dd[262]
        partial = {s: (r if i < 10 or s == swing.BENCH else [x for x in r if x[0] != day])   # the fetch failed for most stocks
                   for i, (s, r) in enumerate(self.bars.items())}
        after = swing.step_portfolio(pf, partial, day)
        self.assertIsNone(after['pending'])                                      # nothing decided...
        self.assertEqual(len(after['holdings']), len(pf['holdings']))            # ...nothing sold
        self.assertGreaterEqual(after['since_rebalance'], swing.REBALANCE_EVERY) # and it looks again tomorrow

    def _halved(self, sym, k=0.5):
        return [[r[0], r[1] * k, r[2] * k, r[3] * k, r[4] * k, r[5] / k] for r in self.bars[sym]]

    def test_split_in_a_holding_is_restated_not_booked_as_a_loss(self):
        pf = swing.step_portfolio(None, self.bars, self.dd[260])
        pf = swing.step_portfolio(pf, self.bars, self.dd[261])
        h0 = dict(pf['holdings'][0]); before = pf['curve'][-1][1]
        new = self._halved(h0['symbol'])                                         # history re-stated after a 1:1 bonus
        ratio = swing.restatement_ratio(self.bars[h0['symbol']][:262], new[:263])
        self.assertAlmostEqual(ratio, 0.5)
        pf = swing.adjust_for_corporate_actions(pf, {h0['symbol']: ratio})
        h1 = pf['holdings'][0]
        self.assertAlmostEqual(h1['qty'], h0['qty'] * 2); self.assertAlmostEqual(h1['entry'], h0['entry'] / 2)
        pf = swing.step_portfolio(pf, {**self.bars, h0['symbol']: new}, self.dd[262])
        self.assertLess(abs(pf['curve'][-1][1] / before - 1), 0.02)              # value unchanged apart from a day's move

    def test_a_small_bonus_is_caught_and_small_holdings_are_not_distorted_by_rounding(self):
        sym = 'NSE:S000-EQ'; k = 10 / 11                                         # 1:10 bonus: prices fall about 9%
        self.assertAlmostEqual(swing.restatement_ratio(self.bars[sym], self._halved(sym, k)), k, places=4)
        pf = {'holdings': [{'symbol': sym, 'qty': 3, 'entry': 2200.0, 'day': self.dd[200], 'last': 2400.0}]}
        pf = swing.adjust_for_corporate_actions(pf, {sym: k})
        h = pf['holdings'][0]
        self.assertAlmostEqual(h['qty'] * h['last'], 3 * 2400.0, delta=1.0)      # 3.3 shares, same money

    def test_a_late_restatement_is_still_caught(self):
        sym = 'NSE:S000-EQ'; full = self.bars[sym][:262]; ex = 252                # ex-date 10 sessions ago
        old = full[:ex] + [[r[0], r[1] / 2, r[2] / 2, r[3] / 2, r[4] / 2, r[5] * 2] for r in full[ex:]]   # stored: old terms, then new
        new = [[r[0], r[1] / 2, r[2] / 2, r[3] / 2, r[4] / 2, r[5] * 2] for r in full]                     # FYERS restates only now
        self.assertAlmostEqual(swing.restatement_ratio(old, new), 0.5)
        zeros = [[r[0], 0, 0, 0, 0, 0] for r in full]
        self.assertIsNone(swing.restatement_ratio(full, zeros))                  # corrupt data never raises

    def test_a_holding_bought_after_the_ex_date_is_left_alone(self):
        sym = 'NSE:S000-EQ'; new = self._halved(sym)
        day = self.dd[258]; o = swing._px({sym: new}, sym, day, 1)
        pf = {'holdings': [{'symbol': sym, 'qty': 10, 'entry': o, 'day': day, 'last': o, 'last_day': day}]}
        pf = swing.adjust_for_corporate_actions(pf, {sym: 0.5}, {sym: new})
        self.assertEqual(pf['holdings'][0]['qty'], 10)

    def test_a_one_day_price_correction_is_not_mistaken_for_a_split(self):
        sym = 'NSE:S000-EQ'; old = self.bars[sym][:262]
        new = [list(r) for r in old]
        new[-3][4] *= 0.96                                                       # one past close revised by 4%
        self.assertIsNone(swing.restatement_ratio(old, new))
        new[-1][4] *= 0.90                                                       # even a big revision of the latest day
        self.assertIsNone(swing.restatement_ratio(old, new))
        self.assertIsNone(swing.restatement_ratio(old, old))
        new = [list(r) for r in old]; new[3][4] *= 0.96                           # ...or of an old day
        self.assertIsNone(swing.restatement_ratio(old, new))

    def test_todays_forming_bar_is_ignored_until_the_close(self):
        from unittest.mock import patch
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.models import Base, SwingBars
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng); db = sessionmaker(bind=eng, autoflush=False, future=True)()
        for s, r in self.bars.items():
            db.add(SwingBars(symbol=s, bars=json.dumps(r[:271])))
        db.commit()
        today, yesterday = self.dd[270], self.dd[269]
        with patch.object(swing, 'final_day_cutoff', return_value=yesterday):   # 11:00: today's bar is still forming
            out = swing.recompute(db)
        self.assertEqual(out['day'], yesterday)
        self.assertEqual(swing._get(db, 'portfolio')['curve'][-1][0], yesterday)
        with patch.object(swing, 'final_day_cutoff', return_value=today):       # after the close
            out = swing.recompute(db)
        self.assertEqual(out['day'], today)
        self.assertEqual([c[0] for c in swing._get(db, 'portfolio')['curve']], [yesterday, today])

    def test_buy_waiting_on_an_unfilled_sell_is_carried_too(self):
        pf = swing.step_portfolio(None, self.bars, self.dd[260])
        pf = swing.step_portfolio(pf, self.bars, self.dd[261])                   # 20 holdings: full
        victim, newcomer = pf['holdings'][0]['symbol'], 'NSE:S039-EQ'
        self.assertNotIn(newcomer, [h['symbol'] for h in pf['holdings']])
        pf['pending'] = {'decided': self.dd[261], 'sell': [victim], 'buy': [newcomer], 'market_ok': True}
        halted = {**self.bars, victim: [r for r in self.bars[victim] if r[0] != self.dd[262]]}
        pf = swing.step_portfolio(pf, halted, self.dd[262])
        self.assertEqual((pf['pending']['sell'], pf['pending']['buy']), ([victim], [newcomer]))
        pf = swing.step_portfolio(pf, self.bars, self.dd[263])
        syms = [h['symbol'] for h in pf['holdings']]
        self.assertIn(newcomer, syms); self.assertNotIn(victim, syms); self.assertEqual(len(syms), swing.SLOTS)

    def test_symbols_that_left_the_index_list_are_ignored(self):
        from unittest.mock import patch
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.models import Base, SwingBars
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng); db = sessionmaker(bind=eng, autoflush=False, future=True)()
        for s, r in self.bars.items():
            db.add(SwingBars(symbol=s, bars=json.dumps(r[:271])))
        for i in range(30):                                                      # 30 leftovers with no bar for today
            db.add(SwingBars(symbol=f'NSE:GONE{i}-EQ', bars=json.dumps(self.bars['NSE:S001-EQ'][:200])))
        db.commit()
        current = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'final_day_cutoff', return_value=self.dd[270]), \
             patch.object(swing, 'universe_symbols', return_value=current):
            out = swing.recompute(db)
        self.assertTrue(out['complete'])                                         # leftovers do not count as "missing"
        self.assertFalse([p for p in out['picks'] if 'GONE' in p['symbol']])

    def test_second_refresh_in_the_same_process_does_not_release_the_running_one(self):
        from unittest.mock import Mock
        self.assertTrue(swing._job_lock.acquire(blocking=False))                # a refresh is "running" in another thread
        try:
            out = swing.refresh(Mock())
            self.assertEqual((out['ok'], out['busy']), (False, True))
            self.assertTrue(swing._job_lock.locked())                            # still held by its owner
        finally:
            swing._job_lock.release()

    def test_the_list_file_is_found_under_either_name(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        rows = ('Company Name,Industry,Symbol,Series,ISIN Code\n' + ''.join(f'C{i},X,SYM{i},EQ,IN{i}\n' for i in range(120))
                + 'B,X,BOND,BE,IN\n')
        for name in ('universe_nifty500.csv', 'nifty500.csv'):                   # scanner pod's volume / image copy
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / 'data').mkdir(); (Path(d) / 'data' / name).write_text(rows)
                with patch('radar.utils.ROOT', Path(d)):
                    got = swing.universe_symbols()
            self.assertEqual((len(got), got[0]), (120, 'NSE:SYM0-EQ'), name)
        with tempfile.TemporaryDirectory() as d, patch('radar.utils.ROOT', Path(d)):
            self.assertEqual(swing.universe_symbols(), [])

    def test_a_short_reply_never_wipes_stored_history(self):
        old = [[d, 1, 1, 1, 1, 1] for d in self.dd[:250]]
        merged = swing.merge_rows(old, [[self.dd[249], 2, 2, 2, 2, 2], [self.dd[250], 3, 3, 3, 3, 3]])
        self.assertEqual((len(merged), merged[-1][0], merged[-2][4]), (251, self.dd[250], 2))
        self.assertEqual(swing.merge_rows(old, []), old)


class RefreshJobTest(unittest.TestCase):
    """The whole job against a database and a fake broker: fetch -> store -> list -> paper portfolio."""
    def setUp(self):
        from unittest.mock import patch
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.models import Base
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng); self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        self.dd = days(300)
        self.src = {swing.BENCH: series(self.dd, 20000, 0.05)}
        for i in range(40):
            self.src[f'NSE:S{i:03d}-EQ'] = series(self.dd, 100, 0.30 - i * 0.004, vol=1e6 * (200 - i))
        self.upto = 270                                   # index of the last session the "broker" has published
        self.down = set()
        self.calls = []

        def fetch(app_id, token, *, symbol, days=360):
            self.calls.append(symbol)
            if symbol in self.down:
                raise RuntimeError('no answer')
            rows = self.src.get(symbol, [])[:self.upto + 1]
            return rows[-8:] if days <= 10 else rows[-245:]
        self.uni = [s for s in self.src if s != swing.BENCH]
        self.web = []                                     # what the index provider's download returns
        for p in (patch('server.broker_orders.fetch_daily_bars', side_effect=fetch),
                  patch.object(swing, '_creds', return_value=('A', 'T')),
                  patch.object(swing, 'universe_symbols', side_effect=lambda: list(self.uni)),
                  patch.object(swing, '_download_universe', side_effect=lambda: list(self.web)),
                  patch.object(swing, 'JOB_GAP_SECONDS', 0)):
            p.start(); self.addCleanup(p.stop)

    def _run(self, cutoff, **kw):
        from unittest.mock import patch
        with patch.object(swing, 'final_day_cutoff', return_value=cutoff):
            return swing.refresh(self.db, **kw)

    def test_first_run_builds_the_list_and_the_next_day_fills_the_orders(self):
        out = self._run(self.dd[270], strict=True)
        self.assertTrue(out['ok']); self.assertEqual((out['day'], len(out['picks'])), (self.dd[270], swing.SLOTS))
        self.assertFalse(swing.status(self.db)['running'])
        self.upto = 271
        self.assertTrue(self._run(self.dd[271], strict=True)['ok'])
        pf = swing._get(self.db, 'portfolio')
        self.assertEqual(len(pf['holdings']), swing.SLOTS); self.assertEqual(pf['holdings'][0]['day'], self.dd[271])
        again = self._run(self.dd[271], strict=True)                             # same day again: nothing changes
        self.assertTrue(again['ok']); self.assertEqual(swing._get(self.db, 'portfolio'), pf)

    def test_scheduled_run_stops_after_one_request_when_todays_bar_is_missing(self):
        from datetime import date, timedelta
        tomorrow = (date.fromisoformat(self.dd[270]) + timedelta(days=1)).isoformat()
        out = self._run(tomorrow, strict=True)
        self.assertEqual((out['ok'], out.get('no_bar'), self.calls), (False, True, [swing.BENCH]))

    def test_manual_run_on_a_weekend_loads_the_last_session(self):
        from datetime import date, timedelta
        sunday = (date.fromisoformat(self.dd[270]) + timedelta(days=2)).isoformat()
        out = self._run(sunday)
        self.assertTrue(out['ok']); self.assertEqual(out['day'], self.dd[270])

    def test_broker_outage_part_way_is_not_reported_as_done(self):
        self._run(self.dd[270], strict=True)
        self.upto = 271; self.down = set(self.uni[5:])
        out = self._run(self.dd[271], strict=True)
        self.assertFalse(out['ok'])
        self.assertFalse(swing._get(self.db, 'latest')['complete'])               # and the list is marked incomplete

    def test_bonus_in_a_holding_flows_through_without_a_fake_loss_and_only_once(self):
        self._run(self.dd[270], strict=True); self.upto = 271; self._run(self.dd[271], strict=True)
        pf = swing._get(self.db, 'portfolio'); h0 = dict(pf['holdings'][0]); before = pf['curve'][-1][1]
        sym = h0['symbol']
        self.src[sym] = [[r[0], r[1] / 2, r[2] / 2, r[3] / 2, r[4] / 2, r[5] * 2] for r in self.src[sym]]   # 1:1 bonus
        self.upto = 272; self.assertTrue(self._run(self.dd[272], strict=True)['ok'])
        pf = swing._get(self.db, 'portfolio'); h1 = next(h for h in pf['holdings'] if h['symbol'] == sym)
        self.assertAlmostEqual(h1['qty'], h0['qty'] * 2); self.assertLess(abs(pf['curve'][-1][1] / before - 1), 0.02)
        self.assertEqual(swing._get(self.db, 'restated'), {})
        self.upto = 273; self._run(self.dd[273], strict=True)                    # next day: not applied again
        h2 = next(h for h in swing._get(self.db, 'portfolio')['holdings'] if h['symbol'] == sym)
        self.assertAlmostEqual(h2['qty'], h0['qty'] * 2)

    def test_a_pod_without_the_list_file_uses_the_stored_list_and_never_succeeds_empty(self):
        saved, self.uni = list(self.uni), []                                     # this pod has no list file
        out = self._run(self.dd[270], strict=True)
        self.assertFalse(out['ok']); self.assertIn('Nifty 500 list', out['message'])
        self.assertEqual(self.calls, [swing.BENCH])                              # nothing fetched, nothing recorded
        self.assertIsNone(swing._get(self.db, 'portfolio'))
        self.uni = saved; self.assertTrue(self._run(self.dd[270], strict=True)['ok'])   # a pod with the file ran once
        self.uni = []; self.upto = 271
        self.assertTrue(self._run(self.dd[271], strict=True)['ok'])              # the file-less pod now has the list
        self.assertEqual(len(swing._get(self.db, 'portfolio')['holdings']), swing.SLOTS)

    def test_a_holding_that_left_the_index_list_is_still_fetched(self):
        from datetime import datetime, timedelta
        self._run(self.dd[270], strict=True); self.upto = 271; self._run(self.dd[271], strict=True)
        gone = swing._get(self.db, 'portfolio')['holdings'][0]['symbol']
        self.web = [s for s in self.uni if s != gone]                            # the index dropped it...
        doc = swing._get(self.db, 'universe'); doc['at'] = (datetime.utcnow() - timedelta(days=40)).isoformat()
        swing._put(self.db, 'universe', doc)                                     # ...and our copy is due for renewal
        self.calls.clear(); self.upto = 272
        self.assertTrue(self._run(self.dd[272], strict=True)['ok'])
        self.assertNotIn(gone, swing._get(self.db, 'universe')['symbols'])
        self.assertIn(gone, self.calls)
        h = next(h for h in swing._get(self.db, 'portfolio')['holdings'] if h['symbol'] == gone)
        self.assertEqual(h['last_day'], self.dd[272])

    def test_one_list_for_every_pod_and_a_failed_download_keeps_the_stored_copy(self):
        self.web = self.uni[:30] + ['NSE:NEW-EQ']                                # the provider's list wins over disk
        self._run(self.dd[270], strict=True)
        self.assertEqual(swing._get(self.db, 'universe')['symbols'], self.web)
        self.uni, self.web = [], []                                              # another pod: no file, download down
        self.calls.clear(); self.upto = 271; self._run(self.dd[271], strict=True)
        self.assertIn('NSE:NEW-EQ', self.calls); self.assertNotIn('NSE:S035-EQ', self.calls)

if __name__ == '__main__':
    unittest.main()
