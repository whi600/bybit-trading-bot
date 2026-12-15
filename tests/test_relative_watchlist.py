from decimal import Decimal
from time import monotonic, sleep
from unittest import TestCase

from terminal.relative_watchlist import H4_MS, RelativeWatchlist, change_from_closed_candles, relative_move


BOUNDARY = 125_000 * H4_MS


def kline(last):
    rows = [[str(BOUNDARY - i * H4_MS), 100, 110, 90, last if i == 1 else 100] for i in range(1, 8)]
    return [[str(BOUNDARY), 100, 1_000, 1, 1_000], *rows]


class RelativeWatchlistTests(TestCase):
    def test_closed_window_and_thresholds(self):
        self.assertEqual(change_from_closed_candles(kline(106), BOUNDARY), Decimal(".06"))
        with self.assertRaises(ValueError):
            change_from_closed_candles(kline(106)[:-1], BOUNDARY)
        self.assertIsNotNone(relative_move("ALTUSDT", Decimal(".06"), Decimal(".02"), 100))
        self.assertIsNotNone(relative_move("ALTUSDT", Decimal("-.06"), Decimal("-.02"), 100))
        self.assertIsNone(relative_move("ALTUSDT", Decimal(".05"), Decimal(".02"), 100))
        self.assertIsNone(relative_move("ALTUSDT", Decimal(".10"), Decimal(".021"), 100))

    def test_scans_public_closed_candles_once_and_exposes_missing_coverage(self):
        seen = []
        contracts = ("SUSHIUSDT", "EXAMPLEUSDT", "MISSINGUSDT", "STOCKUSDT")

        def request(endpoint, **params):
            seen.append((endpoint, params))
            self.assertEqual(params["category"], "linear")
            if endpoint == "instruments-info":
                return {"result": {"list": [
                    {"symbol": name, "quoteCoin": "USDT", "contractType": "LinearPerpetual",
                     "status": "Trading", "launchTime": str(BOUNDARY - 30 * H4_MS),
                     "underlyingTicker": "STOCK" if name == "STOCKUSDT" else ""} for name in contracts
                ]}}
            if endpoint == "tickers":
                return {"time": BOUNDARY + 1_000,
                        "result": {"list": [{"symbol": name, "turnover24h": "900"} for name in contracts]}}
            self.assertEqual(endpoint, "kline")
            self.assertEqual((params["interval"], params["end"]), (240, BOUNDARY - 1))
            prices = {"BTCUSDT": 101, "SUSHIUSDT": 106, "EXAMPLEUSDT": 94}
            rows = kline(prices[params["symbol"]]) if params["symbol"] in prices else []
            return {"result": {"list": rows}}

        watchlist = RelativeWatchlist("bybit", request=request, clock=lambda: BOUNDARY + 1_000)
        self.addCleanup(watchlist.close)
        until = monotonic() + 3
        while (result := watchlist.snapshot())["status"] == "loading" and monotonic() < until:
            sleep(.01)
        self.assertEqual(result["status"], "partial")
        self.assertEqual((result["screened"], result["universe"], result["as_of"]), (2, 3, BOUNDARY))
        self.assertEqual([row["symbol"] for row in result["items"]], ["EXAMPLEUSDT", "SUSHIUSDT"])
        size = len(seen)
        watchlist.snapshot()
        self.assertEqual(len(seen), size)

    def test_replay_does_not_make_public_requests(self):
        watchlist = RelativeWatchlist("replay", request=lambda *args, **kwargs: self.fail("Bybit called in replay"))
        self.addCleanup(watchlist.close)
        self.assertEqual(watchlist.snapshot()["status"], "replay")
