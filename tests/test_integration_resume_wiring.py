"""Integration (smcrvol x Scanner v2): the P2 resume must reproduce what the live service wires around the
engines - the feed-gap callback on the candle builder (SMC's unbarred outage volume) and the SMC correction to
every official candle the reconcile loop takes in (smc_reconcile_official)."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_resume import CFG, DAY, OPEN, make_session, new_engine, write_inputs
from tests.test_v2_resume_hardening import BootFixture, smc_engine_with_history


class ReplayBuilderWiringTest(BootFixture):
    def test_the_replay_builder_hands_feed_gap_volume_to_smc_like_the_live_one(self):
        from radar import service
        seen = {}

        def capture(engine, smc_engine, journal, tick_root, now, builder, config, **kw):
            seen['on_gap'] = builder.on_gap
            raise RuntimeError('captured')          # -> the old restore; only the wiring is under test

        smc = smc_engine_with_history()
        with patch('radar.resume.resume_session', side_effect=capture):
            service._resume_or_fall_back(new_engine(), smc, self.journal, CFG, 'u1')
        self.assertEqual(seen['on_gap'], smc.add_unbarred_volume)

    def test_no_smc_engine_no_callback(self):
        from radar import service
        seen = {}

        def capture(engine, smc_engine, journal, tick_root, now, builder, config, **kw):
            seen['on_gap'] = builder.on_gap
            raise RuntimeError('captured')

        with patch('radar.resume.resume_session', side_effect=capture):
            service._resume_or_fall_back(new_engine(), None, self.journal, CFG, 'u1')
        self.assertIsNone(seen['on_gap'])


class ReplayOfficialCandlesToSmcTest(unittest.TestCase):
    def _run(self, cfg):
        import tempfile
        from radar.aggregator import LiveCandleBuilder
        from radar.resume import resume_session
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        ticks, officials = make_session(5, minutes=40)
        j = write_inputs(tmp.name, ticks, officials)
        got = []
        smc = SimpleNamespace(process_candle=lambda *a: None, process_tick=lambda *a: None,
                              reconcile_official=lambda sym, bars: got.extend((sym, b.at) for b in bars) or 0)
        resume_session(new_engine(), smc, j, tmp.name, OPEN + timedelta(minutes=40), LiveCandleBuilder(bar_minutes=5), cfg)
        return got, officials

    def test_every_official_candle_taken_in_also_corrects_smc(self):
        got, officials = self._run(CFG)
        self.assertTrue(got)
        self.assertTrue(all(at.date() == DAY for _, at in got))
        self.assertLessEqual({(s, c.at) for _, s, c in officials if _ <= OPEN + timedelta(minutes=40)} - set(got), set())

    def test_switch_off_no_correction(self):
        got, _ = self._run(dict(CFG, smc_reconcile_official=False))
        self.assertEqual(got, [])
