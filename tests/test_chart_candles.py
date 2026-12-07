"""Pure tests for the real in-app chart payload (scanners._chart_payload): native passthrough,
tf aggregation, and opening-range high/low. `time` is the bar's UTC epoch (the frontend shifts to
IST for display, like the Replay chart)."""
import unittest
from datetime import date

from radar.utils import market_dt
from server.scanners import _chart_payload

DAY = date(2026, 12, 7)


def rows(*specs):
    # specs: (hh:mm, open, high, low, close, volume) at IST-aware bar starts
    return [(market_dt(DAY, t), o, h, l, c, v) for (t, o, h, l, c, v) in specs]


class ChartPayloadTest(unittest.TestCase):
    def test_native_passthrough_and_opening_range(self):
        r = rows(('09:15', 100, 102, 99, 101, 10),
                 ('09:20', 101, 103, 100, 102, 20),
                 ('09:25', 102, 104, 101, 103, 30))
        p = _chart_payload(r, 'X', DAY.isoformat(), '5m', 5, '09:15', 5)
        self.assertEqual(len(p['candles']), 3)
        # OR window [09:15, 09:20) -> only the 09:15 bar
        self.assertEqual((p['or_high'], p['or_low']), (102, 99))
        # time is the UTC epoch of the IST bar start
        self.assertEqual(p['candles'][0]['time'], int(market_dt(DAY, '09:15').timestamp()))

    def test_aggregate_5m_to_15m(self):
        r = rows(('09:15', 100, 105, 99, 101, 10),
                 ('09:20', 101, 106, 100, 102, 20),
                 ('09:25', 102, 104, 98, 103, 30),
                 ('09:30', 103, 107, 101, 104, 40))
        p = _chart_payload(r, 'X', DAY.isoformat(), '15m', 5, '09:15', 5)
        # 09:15/09:20/09:25 fall in one 15m bucket (IST :15–:30); 09:30 starts the next
        self.assertEqual(len(p['candles']), 2)
        b0 = p['candles'][0]
        self.assertEqual((b0['open'], b0['high'], b0['low'], b0['close'], b0['volume']),
                         (100, 106, 98, 103, 60))
        self.assertEqual(p['candles'][1]['volume'], 40)

    def test_cannot_synthesise_finer_than_native(self):
        # 1m requested but native is 5m -> serve native (one bar per 5m), never fabricate 1m bars
        r = rows(('09:15', 100, 102, 99, 101, 10), ('09:20', 101, 103, 100, 102, 20))
        p = _chart_payload(r, 'X', DAY.isoformat(), '1m', 5, '09:15', 5)
        self.assertEqual(len(p['candles']), 2)


if __name__ == '__main__':
    unittest.main()
