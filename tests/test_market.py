import io
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from terminal import market


SYMBOL = "BTCUSDT"
NOW = 1_800_000_010_000
BAR = NOW // market.MINUTE_MS * market.MINUTE_MS - market.MINUTE_MS


def _book(ts, update, bids, asks, mode="delta"):
    return {"topic": "orderbook.50.BTCUSDT", "type": mode, "ts": ts,
            "data": {"s": SYMBOL, "u": update, "b": bids, "a": asks}}


def _ticker(ts, sequence, fields, mode="delta"):
    return {"topic": "tickers.BTCUSDT", "type": mode, "ts": ts, "cs": sequence,
            "data": {"symbol": SYMBOL, **fields}}


def _candle(ts, confirmed, close="101"):
    return {"topic": "kline.1.BTCUSDT", "type": "snapshot", "ts": ts,
            "data": [{"start": BAR, "interval": "1", "open": "100", "high": "103",
                      "low": "99", "close": close, "volume": "1.2", "confirm": confirmed}]}


class BybitParserTests(unittest.TestCase):
    def setUp(self):
        self.feed = market.MarketFeed("bybit")
        self.feed._set_status("live", "test")
        self.clock = patch("terminal.market._now_ms", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_book_requires_snapshot_and_applies_delta_deletion(self):
        self.feed._apply_bybit(_book(NOW - 500, 11, [["100", "2"]], [["101", "3"]]), NOW - 499)
        self.assertIsNone(self.feed.snapshot(SYMBOL)["bid"])
        self.feed._apply_bybit(_book(NOW - 400, 12, [["100", "2"], ["99", "5"]],
                                     [["101", "3"]], "snapshot"), NOW - 399)
        self.feed._apply_bybit(_ticker(NOW - 300, 65, {"lastPrice": "101", "fundingRate": "-0.0001"},
                                       "snapshot"), NOW - 295)
        self.feed._apply_bybit(_book(NOW - 200, 13, [["100", "0"]], [["101", "4"]]), NOW - 199)
        self.feed._apply_bybit(_ticker(NOW - 150, 67, {"markPrice": "101.5"}), NOW - 148)
        self.feed._apply_bybit(_ticker(NOW - 160, 66, {"lastPrice": "103"}), NOW - 144)
        self.feed._apply_bybit(_book(NOW - 210, 12, [["100", "9"]], []), NOW - 120)

        snap = self.feed.snapshot(SYMBOL)
        self.assertEqual((snap["bid"], snap["ask"], snap["spread"], snap["price"]), (99, 101, 2, 101))
        self.assertEqual(snap["age_ms"], 200)
        self.assertEqual(snap["ts"], NOW - 148)
        self.assertEqual(snap["mark_price"], 101.5)
        self.assertEqual(snap["funding_rate"], -0.0001)
        self.assertTrue(snap["fresh"])
        quotes = self.feed.quotes(SYMBOL, NOW - 450, NOW)
        self.assertEqual([(quote["ts"], quote["bid"]) for quote in quotes], [(NOW - 400, 100), (NOW - 200, 99)])

        self.feed._apply_bybit(_book(NOW - 100, 1, [["90", "2"]], [["110", "3"]], "snapshot"), NOW - 99)
        self.assertEqual(self.feed.snapshot(SYMBOL)["bid"], 90)
        self.feed._set_status("reconnecting", "test")
        self.assertFalse(self.feed.snapshot(SYMBOL)["fresh"])

    def test_quote_receipt_cannot_refresh_old_market_timestamp(self):
        delayed = NOW - market.MAX_AGE_MS - 1
        self.feed._apply_bybit(_book(delayed, 3, [["100", "2"]], [["101", "3"]], "snapshot"), NOW)
        self.feed._apply_bybit(_ticker(NOW, 4, {"lastPrice": "101"}, "snapshot"), NOW)
        self.assertFalse(self.feed.snapshot(SYMBOL)["fresh"])
        self.assertEqual(self.feed.quotes(SYMBOL, 0, NOW), [])

    def test_level_hold_pairs_have_public_depth_without_replacing_strategy_quotes(self):
        symbol = "DOGEUSDT"
        self.assertIn(symbol, market.market_symbols("bybit"))
        self.assertNotIn(symbol, market.market_symbols("replay"))
        self.feed.level_tape.enable(True)
        ticker = {"topic": f"tickers.{symbol}", "type": "snapshot", "ts": NOW, "cs": 1,
                  "data": {"symbol": symbol, "lastPrice": "0.12", "markPrice": "0.12"}}
        self.feed._apply_bybit(ticker, NOW)
        for depth, bid in ((50, "0.1198"), (1, "0.1199")):
            book = {"topic": f"orderbook.{depth}.{symbol}", "type": "snapshot", "ts": NOW,
                    "data": {"s": symbol, "u": 1, "b": [[bid, "10"]], "a": [["0.1201", "10"]]}}
            self.feed._apply_bybit(book, NOW)
        self.assertTrue(self.feed.snapshot(symbol)["fresh"])
        self.assertEqual(self.feed.order_book(symbol)["bids"][0][0], .1198)
        self.assertEqual(self.feed.level_tape.snapshot(symbol, NOW)["bid"], .1199)

    def test_on_demand_depth_does_not_replace_live_top_quote(self):
        symbol = "DOGEUSDT"
        feed = market.MarketFeed("bybit", on_demand_depth=True)
        feed._set_status("live", "test")
        feed.level_tape.enable(True)
        feed._apply_bybit({"topic": f"tickers.{symbol}", "type": "snapshot", "ts": NOW, "cs": 1,
                          "data": {"symbol": symbol, "lastPrice": "0.12"}}, NOW)
        for depth, bids in ((1, [[".1199", "10"]]), (50, [[".1198", "10"], [".1197", "12"]])):
            message = {"topic": f"orderbook.{depth}.{symbol}", "type": "snapshot", "ts": NOW,
                       "data": {"s": symbol, "u": 1, "b": bids, "a": [[".1201", "10"]]}}
            if depth == 50:
                self.assertEqual(feed.order_book(symbol)["bids"], [(.1199, 10)])
                self.assertEqual(feed._active_depth(market.time.monotonic()), {symbol})
            feed._apply_bybit(message, NOW)

        self.assertEqual(feed.order_book(symbol)["bids"], [(.1198, 10), (.1197, 12)])
        self.assertEqual(feed.snapshot(symbol)["bid"], .1199)
        self.assertEqual(feed.level_tape.snapshot(symbol, NOW)["bid"], .1199)
        self.assertFalse(feed._active_depth(market.time.monotonic() + market.DEPTH_IDLE_SECONDS))
        self.assertEqual(feed.order_book(symbol)["bids"], [(.1199, 10)])

    def test_decision_snapshot_exposes_only_current_derivatives_and_closed_range(self):
        step = 5 * market.MINUTE_MS
        boundary = NOW // step * step
        state = self.feed._state(SYMBOL)
        for start in range(boundary - 13 * step, boundary + step, step):
            high = "140" if start >= boundary - step else "110"
            closed = start < boundary
            candle = market.Candle.parse(start, "100", high, "95", "101", "5", closed, "5")
            state.add_candle("5", candle, start + step if closed else NOW)
        self.feed._apply_bybit(_ticker(NOW, 2, {"lastPrice": "101", "markPrice": "102", "indexPrice": "103",
                                               "nextFundingTime": str(NOW + step), "fundingRate": "-0.00001"},
                                        "snapshot"), NOW)
        snap = self.feed.decision_snapshot(SYMBOL)
        self.assertEqual(snap["range_5m"]["previous_high"], 110)
        self.assertEqual(snap["range_5m"]["last_high"], 140)
        self.assertEqual(snap["derivatives"]["index_price"], 103)
        self.assertEqual(snap["derivatives"]["next_funding_at_ms"], NOW + step)
        with patch("terminal.market._now_ms", return_value=NOW + market.MAX_AGE_MS + 1):
            self.assertNotIn("derivatives", self.feed.decision_snapshot(SYMBOL))

    def test_worker_resubscribes_and_rebuilds_book_after_disconnect(self):
        initial_book = _book(NOW - 200, 10, [["100", "2"]], [["102", "3"]], "snapshot")
        new_book = _book(NOW, 3, [["110", "4"]], [["112", "6"]], "snapshot")
        ignored_delta = _book(NOW - 2, 12, [["999", "4"]], [])
        ticker = _ticker(NOW, 21, {"lastPrice": "111"}, "snapshot")
        first, second = Mock(), Mock()
        first.recv.side_effect = [json.dumps(initial_book), ConnectionError("lost")]
        frames = iter(map(json.dumps, (ignored_delta, new_book, ticker)))

        def second_frame():
            frame = next(frames, None)
            if frame is None:
                self.feed._stop.set()
                return '{"op":"pong"}'
            return frame

        second.recv.side_effect = second_frame
        socket = SimpleNamespace(create_connection=Mock(side_effect=[first, second]),
                                 WebSocketException=ConnectionError, WebSocketTimeoutException=TimeoutError)
        with patch.dict(sys.modules, {"websocket": socket}), \
                patch.object(self.feed._backfill_requested, "set") as request_backfill, \
                patch.object(self.feed._stop, "wait", return_value=False), \
                self.assertLogs(market.LOGGER, level="WARNING") as logs:
            self.feed._run_bybit()

        self.assertIn("lost", logs.output[0])
        self.assertEqual(request_backfill.call_count, 2)
        self.assertEqual(socket.create_connection.call_count, 2)
        first.close.assert_called_once_with(timeout=0)
        second.close.assert_called_once_with(timeout=0)
        topics = json.loads(second.send.call_args_list[0].args[0])["args"]
        self.assertIn("orderbook.50.ETHUSDT", topics)
        self.assertIn("kline.15.BTCUSDT", topics)
        self.assertEqual(self.feed.snapshot(SYMBOL)["bid"], 110)
        self.assertEqual([quote["bid"] for quote in self.feed.quotes(SYMBOL, 0, NOW)], [100, 110])

    def test_pong_does_not_keep_a_silent_price_stream_open(self):
        connection = Mock()
        connection.recv.return_value = '{"op":"pong"}'
        self.feed._socket_factory = Mock(return_value=connection)
        clock = SimpleNamespace(monotonic=Mock(side_effect=(0, 1, 16, 30)))
        with patch.object(market, "time", clock), patch.object(self.feed._stop, "wait", return_value=True), \
                self.assertLogs(market.LOGGER, level="WARNING") as logs:
            self.feed._run_bybit()

        self.assertIn("перестал передавать рыночные данные", logs.output[0])
        self.assertEqual(connection.recv.call_count, 2)
        connection.close.assert_called_once_with(timeout=0)

    def test_trades_deduplicate_and_older_price_does_not_replace_newer(self):
        payload = {"topic": "publicTrade.BTCUSDT", "ts": NOW, "data": [
            {"i": "old", "s": SYMBOL, "T": NOW - 2, "p": "100", "v": "4", "S": "Buy"},
            {"i": "new", "s": SYMBOL, "T": NOW - 1, "p": "101", "v": "2", "S": "Sell"},
        ]}
        self.feed._apply_bybit(payload, NOW)
        self.feed._apply_bybit(payload, NOW)
        payload["data"] = [{"i": "late", "s": SYMBOL, "T": NOW - 3, "p": "88", "v": "2", "S": "Sell"}]
        self.feed._apply_bybit(payload, NOW)

        self.assertEqual(self.feed.snapshot(SYMBOL)["price"], 101)
        self.assertEqual(self.feed.snapshot(SYMBOL)["indicators"]["taker_buy_ratio"], 0.5)
        self.assertEqual([trade["id"] for trade in self.feed.recent_trades(SYMBOL)], ["late", "old", "new"])

    def test_confirmed_chart_candle_cannot_reopen(self):
        self.feed._apply_bybit(_candle(NOW - 2, False, "100"), NOW)
        self.assertFalse(self.feed.candles(SYMBOL)[-1]["confirmed"])
        self.feed._apply_bybit(_candle(NOW - 1, True), NOW)
        self.feed._apply_bybit(_candle(NOW, False, "102"), NOW)
        [candle] = self.feed.candles(SYMBOL)
        self.assertTrue(candle["confirmed"])
        self.assertEqual(candle["close"], 101)
        self.assertEqual(candle["time"], BAR)

    def test_rest_seeds_all_intervals_and_only_past_close_is_confirmed(self):
        def response(request, *, timeout):
            query = parse_qs(urlparse(request.full_url).query)
            self.assertEqual(query["category"], ["linear"])
            self.assertEqual(timeout, 5)
            [interval] = query["interval"]
            [symbol] = query["symbol"]
            step = int(interval) * market.MINUTE_MS
            current = NOW // step * step
            bars = [[str(stamp), "100", "103", "97", "101", "2.001", "208.30"]
                    for stamp in (current, current - step)]
            return io.BytesIO(json.dumps({"retCode": 0, "time": NOW,
                                           "result": {"symbol": symbol, "category": "linear", "list": bars}}).encode())

        with patch("terminal.market.urlopen", side_effect=response) as urlopen:
            self.assertTrue(self.feed._seed_bybit())
            self.assertEqual(urlopen.call_count, len(market.INTERVALS) * len(market.SYMBOLS))
        for symbol in market.SYMBOLS:
            for interval in market.INTERVALS:
                bars = self.feed.candles(symbol, interval)
                self.assertEqual([bar["confirmed"] for bar in bars], [True, False])
                self.assertEqual(bars[1]["time"] - bars[0]["time"], int(interval) * market.MINUTE_MS)
                summary = self.feed.decision_snapshot(symbol)["closed_windows"][f"{interval}m"]
                self.assertEqual(summary["close"], bars[0]["close"])


class ReplayTests(unittest.TestCase):
    def test_both_markets_run_with_ordered_current_bars_and_closed_indicators(self):
        feed = market.MarketFeed()
        feed.start()
        self.addCleanup(feed.stop)
        deadline = time.monotonic() + 4
        while not feed.health()["fresh"] and time.monotonic() < deadline:
            time.sleep(0.02)

        self.assertEqual(feed.health()["status"], "replay")
        for symbol in market.SYMBOLS:
            snapshot = feed.snapshot(symbol)
            self.assertTrue(snapshot["fresh"])
            self.assertTrue(snapshot["synthetic"])
            self.assertTrue(snapshot["indicators"]["history_ready"])
            self.assertLess(snapshot["bid"], snapshot["price"])
            self.assertLess(snapshot["price"], snapshot["ask"])
            self.assertGreater(snapshot["indicators"]["atr_14"], 0)
            for interval in market.INTERVALS:
                candles = feed.candles(symbol, interval, 60)
                self.assertEqual(len(candles), 60)
                self.assertEqual([row["confirmed"] for row in candles], [True] * 59 + [False])
                self.assertEqual(len({row["time"] for row in candles}), 60)
                for row in candles:
                    self.assertLessEqual(row["low"], min(row["open"], row["close"]))
                    self.assertGreaterEqual(row["high"], max(row["open"], row["close"]))
            self.assertTrue(feed.quotes(symbol, 0, market._now_ms()))
        feed.stop()
        self.assertEqual(feed.health()["status"], "stopped")
        self.assertFalse(feed.snapshot(SYMBOL)["fresh"])


class ArchiveTests(unittest.TestCase):
    def test_closed_candles_restore_and_synthetic_data_stay_separate(self):
        with TemporaryDirectory() as temp, patch("terminal.market._now_ms", return_value=NOW):
            path = Path(temp) / "market.sqlite"
            replay = market.MarketFeed("replay", path)
            self.assertFalse(replay.health()["archive_enabled"])
            self.assertFalse(path.exists())
            feed = market.MarketFeed("bybit", path)
            feed._apply_bybit(_candle(NOW - 1, False), NOW)
            self.assertEqual(feed.archived_candles(SYMBOL), [])
            feed._apply_bybit(_candle(NOW, True), NOW)
            reopened = market.MarketFeed("bybit", path)
            self.assertEqual(reopened.candles(SYMBOL), feed.archived_candles(SYMBOL))
            self.assertFalse(reopened.snapshot(SYMBOL)["fresh"])

    def test_read_only_archive_retains_previous_timestamp_and_quote_summary(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "архив.sqlite"
            with patch("terminal.market._now_ms", return_value=NOW):
                feed = market.MarketFeed("bybit", path, archive_quotes=True)
                feed._apply_bybit(_book(NOW - 4_500, 2, [["100", "1"]], [["102", "1"]], "snapshot"), NOW - 4_490)
                feed._apply_bybit(_book(NOW - 3_700, 3, [["101", "1"]], []), NOW - 3_600)
                feed._apply_bybit(_book(NOW, 4, [["101", "0"]], []), NOW)
            late = NOW + 20 * market.DAY_MS
            with patch("terminal.market._now_ms", return_value=late):
                backup = market.MarketArchive(path, read_only=True)
                [bar] = backup.read_quote_bars(SYMBOL, 0, late, 10)
                self.assertEqual(bar["time"], NOW - 5_000)
                self.assertEqual(bar["open_ts"], NOW - 4_500)
                self.assertEqual(bar["ts"], NOW - 3_700)
                self.assertEqual(bar["received_at"], NOW - 3_600)
                self.assertEqual(bar["open"], 101)
                self.assertEqual(bar["high"], 101.5)
                self.assertEqual(bar["samples"], 2)
                with self.assertRaises(sqlite3.OperationalError):
                    backup.write_quote_bar(SYMBOL, feed._quote_bars[SYMBOL])


if __name__ == "__main__":
    unittest.main()
