"""Integration review (final B, 2026-12-19): the live reconcile loop corrects SMC with EVERY copy of an official
candle it fetches, so a later FYERS revision of a bar reaches the live SMC. The candle journal used to keep only
the FIRST copy per bar, so a resumed SMC never saw the revision. The journal now appends a revised copy when the
OHLCV differs (bounded per bar) and the replay applies the latest copy at the time it arrived; the ORB engine keeps
its first-copy rule (an official bar already stored is never re-judged), exactly as live."""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from radar.models import Candle
from radar.resume import read_journal_candles
from radar.service import MAX_CANDLE_REVISIONS, SessionJournal, restore_today_from_local_logs
from tests.test_resume import DAY, OPEN, SYMS, new_engine


def journal(tmp):
    j = SessionJournal(DAY)
    j.root = Path(tmp)
    return j


A = Candle(OPEN, 100.0, 101.0, 99.5, 100.5, 1000)
B = Candle(OPEN, 100.0, 101.2, 99.5, 100.6, 1300)          # FYERS revised the same bar


class JournalRevisions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.j = journal(self.tmp.name)
        self.sym = SYMS[0]
        self.t1 = OPEN + timedelta(minutes=5, seconds=15)
        self.t2 = OPEN + timedelta(minutes=10, seconds=15)

    def rows(self):
        return read_journal_candles(self.j.candles_path, {self.sym}, DAY, 5, OPEN + timedelta(hours=1))

    def test_an_identical_copy_is_not_written_again(self):
        self.j.candle(self.sym, A, self.t1)
        self.j.candle(self.sym, Candle(A.at, A.open, A.high, A.low, A.close, A.volume), self.t2)
        self.assertEqual(len(self.rows()), 1)

    def test_a_revised_copy_is_journalled_with_its_arrival_and_read_back_in_order(self):
        self.j.candle(self.sym, A, self.t1)
        self.j.candle(self.sym, B, self.t2)
        self.j.candle(self.sym, B, self.t2 + timedelta(minutes=5))          # the same revision again: nothing
        got = self.rows()
        self.assertEqual([(ing, c.volume) for ing, _, c in got], [(self.t1, 1000), (self.t2, 1300)])

    def test_revisions_per_bar_are_bounded(self):
        self.j.candle(self.sym, A, self.t1)
        for k in range(MAX_CANDLE_REVISIONS + 5):
            self.j.candle(self.sym, Candle(A.at, A.open, A.high, A.low, A.close, 2000 + k), self.t1 + timedelta(minutes=k + 1))
        self.assertEqual(len(self.rows()), 1 + MAX_CANDLE_REVISIONS)

    def test_replay_gives_smc_the_latest_copy_and_orb_keeps_the_first(self):
        from radar.aggregator import LiveCandleBuilder
        from radar.resume import resume_session
        from tests.test_resume import CFG, write_inputs
        ticks_tmp = tempfile.TemporaryDirectory(); self.addCleanup(ticks_tmp.cleanup)
        write_inputs(ticks_tmp.name, [], [])                              # (an empty tick log)
        j = journal(ticks_tmp.name)
        j.candle(self.sym, A, self.t1)
        j.candle(self.sym, B, self.t2)
        got = []
        smc = SimpleNamespace(process_candle=lambda *a: None, process_tick=lambda *a: None,
                              reconcile_official=lambda s, bars: got.extend((s, b.volume) for b in bars) or 0)
        eng = new_engine()
        resume_session(eng, smc, j, ticks_tmp.name, OPEN + timedelta(minutes=30), LiveCandleBuilder(bar_minutes=5), CFG)
        self.assertEqual([v for s, v in got if s == self.sym], [1000, 1300])     # SMC ends on the revision
        self.assertEqual(eng.states[self.sym].completed[int(OPEN.timestamp())].volume, 1000)   # ORB: first copy

    def test_old_restore_keeps_the_first_copy_and_remembers_the_latest(self):
        self.j.candle(self.sym, A, self.t1)
        self.j.candle(self.sym, B, self.t2)
        j2 = journal(self.tmp.name)                                         # a restart: a fresh journal object
        eng = new_engine()
        restore_today_from_local_logs(eng, j2, observed_at=OPEN + timedelta(minutes=30))
        self.assertEqual(eng.states[self.sym].completed[int(OPEN.timestamp())].volume, 1000)
        j2.candle(self.sym, B, self.t2 + timedelta(minutes=5))              # the revision fetched again: not re-written
        self.assertEqual(len(self.rows()), 2)


class ChartReadsTheLatestCopy(unittest.TestCase):
    def test_a_revised_bar_is_one_candle_on_the_chart_with_the_revised_values(self):
        from unittest.mock import patch
        from server import scanners as sc
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / 'output'; out.mkdir()
        with patch.dict('os.environ', {'RADAR_SCANNER_ID': 'u1'}):
            j = SessionJournal(DAY)
        j.root = out
        j.candle('NSE:X-EQ', A, OPEN + timedelta(minutes=5, seconds=15))
        j.candle('NSE:X-EQ', B, OPEN + timedelta(minutes=10, seconds=15))
        with patch('radar.utils.ROOT', Path(tmp.name)), \
                patch('radar.utils.load_config', return_value={'open_range_start': '09:15', 'open_range_minutes': 5}):
            res = sc._chart_candles_local(None, SimpleNamespace(id=1), 'NSE:X-EQ', DAY.isoformat(), '5m')
        self.assertEqual(len(res['candles']), 1)
        self.assertEqual((res['candles'][0]['high'], res['candles'][0].get('volume')), (101.2, 1300))
