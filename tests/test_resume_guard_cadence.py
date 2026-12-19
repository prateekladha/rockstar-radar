"""Integration review (final B, 2026-12-19): the resume budget guard must also run right after the SMC deep copy
(the biggest single allocation, ~110 MB for 200 stocks x 4,500 candles) and every few seconds of replay - not only
every 20,000 of this scanner's own ticks."""
import os
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_resume import CFG, OPEN, make_session, new_engine, write_inputs
from tests.test_v2_resume_hardening import BootFixture, smc_engine_with_history


class GuardAfterTheSmcCopy(BootFixture):
    def test_memory_grown_by_the_smc_copy_aborts_before_the_replay_starts(self):
        from radar import resume
        rss = iter([100.0] + [100.0 + 2000.0] * 50)                 # the copy took 2 GB
        with patch.object(resume, 'current_rss_mb', side_effect=lambda: next(rss)), \
                patch.object(resume, 'pod_memory_mb', return_value=None), \
                patch.object(resume, 'resume_session') as replay:
            eng, fell_back, crash = self.go(smc_engine_with_history(), {'RADAR_RESUME_MAX_RSS_GROWTH_MB': '450'})
        replay.assert_not_called()
        self.assertIsNone(crash)
        self.assertIn('ResumeBudgetExceeded', self.marker())


class GuardOnTheClock(unittest.TestCase):
    def test_the_guard_runs_on_elapsed_time_not_only_on_the_tick_count(self):
        from radar import resume
        from radar.aggregator import LiveCandleBuilder
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        ticks, officials = make_session(5, minutes=40)
        self.assertLess(len(ticks), resume.GUARD_EVERY_TICKS)
        j = write_inputs(tmp.name, ticks, officials)
        calls = []
        with patch.object(resume, 'GUARD_EVERY_SECONDS', 0.0):
            resume.resume_session(new_engine(), None, j, tmp.name, OPEN + timedelta(minutes=40),
                                  LiveCandleBuilder(bar_minutes=5), CFG, guard=calls.append)
        self.assertGreater(len(calls), len(ticks) // 2)            # every replay step, not just 'end of replay'
