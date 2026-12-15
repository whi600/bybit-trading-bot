import unittest

from terminal.engine import SYMBOLS
from terminal.historical import BUCKET_MS, HistoricalMarket, evaluate


START = 1_795_021_200_000


def quote_bars(start, end):
    bars = {symbol: [] for symbol in SYMBOLS}
    for index, time in enumerate(range(start, end, BUCKET_MS)):
        for symbol, scale in zip(SYMBOLS, (65_000, 3_000), strict=True):
            value = scale * (1 + index * 0.00010)
            bars[symbol].append({"time": time, "ts": time + 4_500, "received_at": time + 4_600,
                                 "bid": value - 0.05, "ask": value + 0.05, "price": value})
    return bars


class HistoricalTests(unittest.TestCase):
    def test_quote_bar_is_invisible_before_it_closes_and_arrives(self):
        bars = quote_bars(START, START + 2 * BUCKET_MS)
        bars["BTCUSDT"][0]["received_at"] = START + 6_000
        market = HistoricalMarket(bars, START + 5_500)
        self.assertFalse(market.snapshot("BTCUSDT")["fresh"])
        self.assertEqual(market.quotes("BTCUSDT", START, START + 10_000), [])
        market.now = START + 6_000
        self.assertTrue(market.snapshot("BTCUSDT")["fresh"])

    def test_replay_uses_integrated_scheduler_and_paper_engine(self):
        end = START + 20 * 60_000
        bars = quote_bars(START - 6 * 60_000, end)
        for series in bars.values():
            for bar in series:
                bar["received_at"] = bar["time"] + BUCKET_MS + 300
        report = evaluate(bars, START, end)
        self.assertEqual(report["sessions"], 1)
        self.assertEqual(report["paper_capital"], {"balance_usdt": 50, "leverage": 10})
        self.assertGreater(report["fresh_pair_fraction"], 0.99)
        self.assertGreater(report["stats"]["closed_trades"], 0)
        self.assertEqual(report["stats"]["settled_trades"], report["stats"]["closed_trades"])
        self.assertEqual(report["wait_reference"]["net_pnl"], 0)

    def test_short_replay_leaves_unresolved_position_open(self):
        end = START + 300_001
        bars = quote_bars(START - 6 * 60_000, end)
        report = evaluate(bars, START, end)
        self.assertEqual(report["stats"]["closed_trades"], 0)
        self.assertEqual(report["stats"]["open_trades"], 1)
