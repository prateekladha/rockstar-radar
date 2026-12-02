"""Safety net for the mid-session under-seed outage (radar.service.topup_smc_seed).

2026-12-02: a mid-session scanner deploy left the SMC engine with ~88 candles/symbol (the cache load fell
through to a rate-limited live fetch), below the 101-candle analysis gate, so `_analyze_symbol` returned
early and the SMC radar silently emptied. `topup_smc_seed` recovers any under-seeded symbol from the
on-disk cache (API-free) + today's restored bars, and reports how many are still short (fail-loud).
"""
import json
import unittest
from datetime import datetime, date
from types import SimpleNamespace
from unittest import mock

from radar.models import Candle, Instrument
from radar.smc_engine import SMCEngine
from radar import service
from radar.utils import IST


def _candle(y, mo, d, hh, mm, vol=1000):
    return Candle(datetime(y, mo, d, hh, mm, tzinfo=IST), 100.0, 101.0, 99.0, 100.5, vol)


def _prior_bars(n):
    # n yesterday-session 5m bars (enough to clear the 101 gate when n>=101)
    out, hh, mm = [], 9, 15
    for _ in range(n):
        out.append(_candle(2026, 12, 1, hh, mm))
        mm += 5
        if mm >= 60:
            hh, mm = hh + 1, mm - 60
    return out


class TopupSmcSeedTest(unittest.TestCase):
    SYM = 'NSE:X-EQ'

    def _engine_pair(self, seeded_n):
        smc = SMCEngine([Instrument(symbol=self.SYM)], {})
        smc.load_historical_candles(self.SYM, _prior_bars(seeded_n))   # under- or well-seeded
        orb = SimpleNamespace(states={self.SYM: SimpleNamespace(completed={})})
        return smc, orb

    def _write_cache(self, tmp_path, bars):
        f = tmp_path / 'smc_cache.json'
        f.write_text(json.dumps({self.SYM: [
            {'at': c.at.isoformat(), 'open': c.open, 'high': c.high,
             'low': c.low, 'close': c.close, 'volume': c.volume} for c in bars]}))
        return f

    def test_reseeds_under_seeded_symbol_from_cache(self):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            smc, orb = self._engine_pair(seeded_n=50)                  # below the 101 gate
            cache = self._write_cache(tmp, _prior_bars(150))          # full prior history on disk
            with mock.patch.object(service, 'smc_cache_path', return_value=cache):
                recovered, still_short = service.topup_smc_seed(orb, smc, date(2026, 12, 2), {})
            self.assertEqual((recovered, still_short), (1, 0))
            self.assertGreaterEqual(len(smc.states[self.SYM].candles), service.SMC_MIN_CANDLES)

    def test_noop_when_all_seeded(self):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            smc, orb = self._engine_pair(seeded_n=120)                 # already above the gate
            before = len(smc.states[self.SYM].candles)
            cache = self._write_cache(pathlib.Path(d), _prior_bars(150))
            with mock.patch.object(service, 'smc_cache_path', return_value=cache):
                self.assertEqual(service.topup_smc_seed(orb, smc, date(2026, 12, 2), {}), (0, 0))
            self.assertEqual(len(smc.states[self.SYM].candles), before)   # untouched

    def test_fail_loud_when_cache_cannot_recover(self):
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            smc, orb = self._engine_pair(seeded_n=50)
            cache = self._write_cache(pathlib.Path(d), _prior_bars(10))   # cache also too thin
            with mock.patch.object(service, 'smc_cache_path', return_value=cache):
                recovered, still_short = service.topup_smc_seed(orb, smc, date(2026, 12, 2), {})
            self.assertEqual(recovered, 0)
            self.assertEqual(still_short, 1)   # surfaced, not silent


if __name__ == '__main__':
    unittest.main()
