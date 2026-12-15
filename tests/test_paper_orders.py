import tempfile
import unittest
from pathlib import Path

from terminal.engine import Engine
from test_engine import Clock, Market


class DeskMarket(Market):
    def __init__(self, clock):
        super().__init__(clock)
        self.mark = 100
        self.index = 100
        self.top_quantity = 2
        self.below_quantity = 20
        self.depth_pending = False

    def snapshot(self, symbol):
        return {**super().snapshot(symbol), "mark_price": self.mark, "index_price": self.index}

    def order_book(self, symbol, limit=20):
        snapshot = self.snapshot(symbol)
        return {"fresh": self.fresh, "ts": self.clock(), "depth_pending": self.depth_pending,
                "bids": [(snapshot["bid"], self.top_quantity), (snapshot["bid"] - .02, self.below_quantity)],
                "asks": [(snapshot["ask"], self.top_quantity), (snapshot["ask"] + .02, self.below_quantity)]}


class PaperOrdersTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "journal.sqlite3"
        self.clock = Clock()
        self.market = DeskMarket(self.clock)
        self.engine = self.open_engine()
        self.addCleanup(lambda: self.engine.close())

    def open_engine(self):
        return Engine(self.market, self.path, clock_ms=self.clock, synchronous_provider=True)

    def test_manual_short_needs_positive_net_on_full_depth_after_30_minutes(self):
        self.engine.close()
        self.market.source = "bybit"
        self.engine = self.open_engine()
        self.engine.paper.place("BTCUSDT", "SHORT", "MARKET", 1, 5, size_mode="COIN")
        entry = self.clock()
        self.market.prices["BTCUSDT"] = 99
        self.clock.jump(30*60_000-1)
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.clock.jump(1)
        self.market.prices["BTCUSDT"] = 99.94  # Gross gain, still a loss after fees.
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.market.prices["BTCUSDT"] = 99
        self.market.depth_pending = True
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.market.depth_pending = False
        self.market.top_quantity = self.market.below_quantity = .01
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.market.below_quantity = 2
        self.clock.jump(250)
        self.engine.tick()
        self.engine.tick()
        trade, = self.engine.list_trades()
        self.assertEqual(trade["closed_at"], entry+30*60_000+250)
        self.assertEqual(trade["close_reason"], "NET_PROFIT_30M")
        self.assertAlmostEqual(trade["exit_price"], (99.01*.01+99.03*.99)*1.0001)
        self.assertGreater(trade["pnl_net"], 0)
        self.assertEqual(len(self.engine.closed_trade_events(0)), 1)

    def test_manual_limit_clock_starts_on_fill_and_caps_legacy_open_order(self):
        self.engine.paper.place("BTCUSDT", "LONG", "LIMIT", 1, 5, size_mode="COIN", limit_price=99)
        self.clock.jump(31*60_000)
        self.market.prices["BTCUSDT"] = 98.95
        self.engine.tick()
        trade, = self.engine.list_trades()
        self.assertEqual(trade["opened_at"], self.clock())
        deadline = self.clock()+90*60_000
        self.assertEqual(trade["deadline_at"], deadline)
        with self.engine._db:
            self.engine._db.execute("UPDATE trades SET deadline_at=NULL WHERE status='OPEN'")
        self.engine.close()
        self.clock.jump(40*60_000)
        self.engine = self.open_engine()
        self.assertEqual(self.engine.list_trades()[0]["deadline_at"], deadline)
        self.market.prices["BTCUSDT"] = 98
        self.clock.jump(50*60_000)
        self.engine.tick()
        result, = self.engine.list_trades()
        self.assertEqual((result["closed_at"], result["close_reason"]), (deadline, "TIME"))
        self.assertLess(result["pnl_net"], 0)

    def test_manual_stop_waiting_for_depth_cannot_run_past_deadline(self):
        self.engine.close()
        self.market.source = "bybit"
        self.engine = self.open_engine()
        self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 1, 5, size_mode="COIN", stop_loss=99)
        deadline = self.clock()+90*60_000
        self.clock.jump(1000)
        self.market.depth_pending = True
        self.market.prices["BTCUSDT"] = 98
        self.market.quote("BTCUSDT", self.clock(), 98)
        self.engine.tick()
        self.assertIn("pending_market_exit", self.engine.list_trades()[0])
        self.clock.jump(90*60_000)
        self.engine.tick()
        trade, = self.engine.list_trades()
        self.assertEqual((trade["closed_at"], trade["close_reason"]), (deadline, "NO_QUOTE"))
        self.assertIsNone(trade["pnl_net"])
        self.assertNotIn("pending_market_exit", trade)

    def test_timer_crosses_deadline_using_last_executable_book_not_future_price(self):
        self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 1, 5, size_mode="COIN")
        deadline = self.clock()+90*60_000
        self.clock.jump(90*60_000-120)
        self.market.prices["BTCUSDT"] = 99
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.clock.jump(250)
        self.market.prices["BTCUSDT"] = 102
        self.engine.tick()
        trade, = self.engine.list_trades()
        self.assertEqual((trade["closed_at"], trade["close_reason"]), (deadline, "TIME"))
        self.assertEqual(trade["exit_quote_at"], deadline-120)
        self.assertLess(trade["pnl_net"], 0)

    def test_market_uses_depth_and_writes_common_trade_journal(self):
        order = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN")
        self.assertEqual(order["status"], "FILLED")
        [trade] = self.engine.list_trades()
        self.assertEqual(trade["order_id"], order["id"])
        self.assertIsNone(trade["signal_id"])
        self.assertEqual(trade["quantity"], 3)
        self.assertAlmostEqual(trade["entry_price"], (2 * 100.01 + 100.03) / 3 * 1.0001, 9)
        self.assertGreater(self.engine.paper.wallet()["margin"], 60)
        self.assertEqual(self.engine.status()["status"], "IDLE")
        closed = self.engine.close_trade(trade["id"])
        self.assertEqual(closed["close_reason"], "MANUAL")
        self.assertEqual(self.engine.paper.wallet()["margin"], 0)
        self.assertAlmostEqual(self.engine.paper.wallet()["balance"], 10_000 + closed["pnl_net"])
        report = self.engine.session_report(trade["session_id"])
        self.assertEqual(report["orders"][0]["trade_id"], trade["id"])
        self.assertEqual(report["stats"]["closed_trades"], 1)

    def test_limit_remains_until_full_quantity_is_available_at_limit(self):
        order = self.engine.paper.place("BTCUSDT", "LONG", "LIMIT", 3, 5, size_mode="COIN", limit_price=100.01)
        self.assertEqual(order["status"], "NEW")
        self.assertFalse(self.engine.list_trades())
        self.assertGreater(self.engine.paper.wallet()["reserved"], 0)
        self.market.prices["BTCUSDT"] = 99.96
        self.clock.jump(1000)
        self.engine.tick()
        [filled] = self.engine.paper.orders()
        self.assertEqual(filled["id"], order["id"])
        self.assertEqual(filled["status"], "FILLED")
        self.assertLessEqual(filled["fill_price"], 100.01)
        self.assertEqual(self.engine.paper.wallet()["reserved"], 0)

    def test_cold_market_order_waits_for_depth_and_retry_is_idempotent(self):
        key = "original-market-request"
        self.market.depth_pending = True
        with self.assertRaisesRegex(ValueError, "стакан Bybit загружается"):
            self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN", request_id=key)
        self.assertEqual(self.engine.paper.orders(), [])
        self.market.depth_pending = False
        order = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN", request_id=key)
        self.assertEqual(order["status"], "FILLED")
        self.engine.close()
        self.engine = self.open_engine()
        retry = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN", request_id=key)
        self.assertEqual(retry["id"], order["id"])
        with self.assertRaisesRegex(ValueError, "идентификатор уже использован"):
            self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 4, 5, size_mode="COIN", request_id=key)
        self.assertEqual(len(self.engine.paper.orders()), 1)

    def test_manual_close_requires_full_visible_quantity(self):
        order = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN")
        self.market.top_quantity = self.market.below_quantity = .01
        with self.assertRaisesRegex(ValueError, "недостаточно объёма"):
            self.engine.close_trade(order["trade_id"])
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.market.top_quantity, self.market.below_quantity = 2, 20
        closed = self.engine.close_trade(order["trade_id"])
        self.assertAlmostEqual(closed["exit_price"], (2 * 99.99 + 99.97) / 3 * .9999, places=9)

    def test_bybit_stop_stays_triggered_after_restart_until_full_depth_returns(self):
        self.engine.close()
        self.market.source = "bybit"
        self.engine = self.open_engine()
        order = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 3, 5, size_mode="COIN", stop_loss=99)
        self.market.top_quantity = self.market.below_quantity = .01
        self.market.prices["BTCUSDT"] = 98.9
        self.clock.jump(1000)
        self.market.quote("BTCUSDT", self.clock(), 98.9)
        self.engine.tick()
        pending = self.engine.list_trades()[0]
        self.assertEqual(pending["status"], "OPEN")
        self.assertEqual(pending["pending_market_exit"], {"at": self.clock(), "reason": "SL"})
        self.engine.close()
        self.engine = self.open_engine()
        self.market.top_quantity, self.market.below_quantity = 2, 20
        self.market.prices["BTCUSDT"] = 99.5
        self.clock.jump(1000)
        self.engine.tick()
        closed = self.engine.list_trades()[0]
        self.assertEqual((closed["id"], closed["status"], closed["close_reason"]),
                         (order["trade_id"], "CLOSED", "SL"))
        self.assertEqual(closed["exit_requested_at"], pending["pending_market_exit"]["at"])

    def test_conditional_trigger_by_mark_then_persisted_limit_survives_restart(self):
        order = self.engine.paper.place("BTCUSDT", "LONG", "CONDITIONAL", 1, 4, size_mode="COIN",
                                        limit_price=99, trigger_price=102, trigger_by="MARK")
        self.market.prices["BTCUSDT"] = 105
        self.engine.tick()
        self.assertEqual(self.engine.paper.orders()[0]["status"], "NEW")
        self.market.mark = 102.1
        self.clock.jump(1000)
        self.engine.tick()
        self.assertEqual(self.engine.paper.orders()[0]["status"], "TRIGGERED")
        self.engine.close()
        self.engine = self.open_engine()
        self.market.prices["BTCUSDT"] = 98.9
        self.market.mark = 99
        self.clock.jump(1000)
        self.engine.tick()
        [filled] = self.engine.paper.orders()
        self.assertEqual(filled["id"], order["id"])
        self.assertEqual(filled["status"], "FILLED")
        self.assertLessEqual(filled["fill_price"], 99)

    def test_stale_data_and_capital_checks_do_not_create_or_fill_orders(self):
        order = self.engine.paper.place("BTCUSDT", "LONG", "LIMIT", 9000, 1, limit_price=99)
        self.assertEqual(order["status"], "NEW")
        with self.assertRaisesRegex(ValueError, "виртуальных USDT"):
            self.engine.paper.place("ETHUSDT", "LONG", "MARKET", 2000, 1)
        self.market.fresh = False
        self.market.prices["BTCUSDT"] = 98
        self.engine.tick()
        self.assertEqual(self.engine.paper.orders()[0]["status"], "NEW")
        self.engine.paper.cancel(order["id"])
        self.market.fresh = True
        self.engine.tick()
        self.assertEqual(self.engine.paper.orders()[0]["status"], "CANCELLED")
        self.assertEqual(self.engine.paper.wallet()["reserved"], 0)
        self.assertFalse(self.engine.list_trades())

    def test_protection_updates_and_one_position_per_contract(self):
        btc = self.engine.paper.place("BTCUSDT", "LONG", "MARKET", 80, 5)
        eth = self.engine.paper.place("ETHUSDT", "SHORT", "MARKET", 50, 5)
        self.assertEqual([btc["status"], eth["status"]], ["FILLED", "FILLED"])
        with self.assertRaisesRegex(ValueError, "уже открыта"):
            self.engine.paper.place("ETHUSDT", "SHORT", "MARKET", 50, 5)
        self.engine.paper.update_exits(eth["trade_id"], stop_loss=51, take_profit=48)
        self.clock.jump(1000)
        self.market.quote("ETHUSDT", self.clock(), 47.9)
        self.engine.tick()
        eth_trade = next(row for row in self.engine.list_trades() if row["symbol"] == "ETHUSDT")
        self.assertEqual(eth_trade["close_reason"], "TP")
        self.assertGreater(eth_trade["pnl_net"], 0)
        self.assertEqual(sum(row["status"] == "OPEN" for row in self.engine.list_trades()), 1)
