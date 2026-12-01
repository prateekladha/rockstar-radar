"""P1 completeness report: reads a captured tick log and reports per-symbol coverage vs the session grid
(the gate that capture is whole before replay is trusted)."""
import tempfile
import unittest
from datetime import datetime

from radar.models import Tick
from radar.tickstore import TickLog
from radar.utils import IST
from server.ticklog import report

DAY = '2026-11-30'


def _t(hh, mm, price, vol, sym):
    return Tick(symbol=sym, price=price, time=datetime(2026, 11, 30, hh, mm, 0, tzinfo=IST), daily_volume=vol)


class TickLogReportTest(unittest.TestCase):
    def test_reports_counts_and_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            log = TickLog(d)
            # TCS: ticks in 3 distinct 5-min buckets (09:15/09:20/09:25) → 3 bars of 75 expected.
            for hh, mm, v in [(9, 15, 10), (9, 20, 20), (9, 25, 30)]:
                log.append(_t(hh, mm, 100 + mm, v, 'NSE:TCS-EQ'))
            # INFY: one bucket → 1 bar.
            log.append(_t(9, 15, 500, 5, 'NSE:INFY-EQ'))
            log.close()

            rep = report(d, DAY)
            self.assertEqual(rep['total_ticks'], 4)
            self.assertEqual(rep['symbols'], 2)
            rows = {r[0]: r for r in rep['rows']}
            tcs = rows['NSE:TCS-EQ']
            self.assertEqual((tcs[1], tcs[2], tcs[3], tcs[4]), (3, 3, 3, 75))  # ticks, bars, present, expected
            self.assertEqual(tcs[5], 72)                                        # 75 - 3 missing
            self.assertEqual(rows['NSE:INFY-EQ'][2], 1)                         # 1 bar

    def test_empty_day_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            rep = report(d, '2026-01-01')
            self.assertEqual(rep['total_ticks'], 0)
            self.assertEqual(rep['symbols'], 0)
            self.assertEqual(rep['rows'], [])


if __name__ == '__main__':
    unittest.main()
