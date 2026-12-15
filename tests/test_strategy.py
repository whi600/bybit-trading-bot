import unittest

from terminal.engine import Engine, SYMBOLS
from terminal.strategy import PythonStrategy

AT = 1_800_000_000_000
STEP = 300_000


def window():
    return [{"time": t, "open": 100.0, "high": 100.3, "low": 99.7,
             "close": 100.0, "volume": 10.0, "confirmed": True}
            for t in range(AT - 13 * STEP, AT, STEP)]


def bar(kind):
    values = window()
    if kind == "breakout":
        values[-1].update(open=100.2, high=100.65, low=100.1, close=100.5, volume=20.0)
    else:
        values[-1].update(open=100.1, high=100.7, low=99.98, close=100.08, volume=20.0)
    return values


class Feed:
    def __init__(self):
        self.now = AT
        self.bid = 100.25
        self.ask = 100.26
        self.bars = bar("breakout")

    def snapshot(self, symbol):
        return {"symbol": symbol, "source": "bybit", "fresh": symbol == SYMBOLS[0],
                "ts": self.now, "exchange_ts": self.now, "snapshot_at_ms": self.now,
                "bid": self.bid, "ask": self.ask, "strategy_bars": self.bars}

    def strategy_snapshot(self, symbol, window_size):
        return self.snapshot(symbol)

    def health(self):
        return {"source": "bybit", "status": "stale", "fresh": False,
                "symbols": {symbol: {"fresh": symbol == SYMBOLS[0]} for symbol in SYMBOLS}}


class PythonStrategyTest(unittest.TestCase):
    def setUp(self):
        self.strategy = PythonStrategy()

    def test_breakout_and_rejection_have_opposite_structural_stops(self):
        for kind, action, bid, ask in (("breakout", "LONG", 100.48, 100.49),
                                      ("failed_breakout", "SHORT", 100.06, 100.07)):
            with self.subTest(kind=kind):
                setup, _ = self.strategy.classify(bar(kind), AT)
                self.assertEqual(setup.kind, kind)
                decision = self.strategy.confirm(setup, {"fresh": True, "bid": bid, "ask": ask})
                self.assertEqual(decision.action, action)
                self.assertTrue(decision.setup_key)
                self.assertAlmostEqual(decision.stop_loss, 100.24 if action == "LONG" else 100.76)

    def test_gap_open_candle_and_inadequate_volume_are_rejected(self):
        for edit in ({"time": AT}, {"confirmed": False}, {"volume": 0}):
            with self.subTest(edit=edit):
                bars = bar("breakout")
                bars[-1].update(edit)
                self.assertIsNone(self.strategy.classify(bars, AT)[0])
        self.assertIsNone(self.strategy.classify(bar("breakout")[:-1], AT)[0])

    def test_live_quote_confirms_or_rejects_even_with_same_candle(self):
        setup, _ = self.strategy.classify(bar("breakout"), AT)
        for bid, ask in ((100.29, 100.31), (101, 101.01), (100.49, 100.49)):
            with self.subTest(bid=bid, ask=ask):
                self.assertEqual(self.strategy.confirm(setup, {"fresh": True, "bid": bid, "ask": ask}).action, "WAIT")

    def test_engine_publishes_before_two_minutes_and_never_repeats_same_setup(self):
        market = Feed()
        engine = Engine(market, ":memory:", self.strategy, continuous=True, clock_ms=lambda: market.now)
        self.addCleanup(engine.close)
        engine.start_session()
        engine.tick()
        self.assertEqual(engine.status()["status"], "RUNNING")
        self.assertEqual(engine.list_signals(symbol=SYMBOLS[0])[0]["action"], "WAIT")
        market.now += 250
        market.bid, market.ask = 100.48, 100.49
        engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        self.assertEqual(signal["status"], "ACTIVE")
        self.assertEqual(signal["created_at"], AT + 250)
        self.assertEqual(signal["stop_loss"], 100.24)
        self.assertGreaterEqual(signal["reward_risk"], 3)
        market.now += 250
        market.bid, market.ask = 100.29, 100.31
        engine.tick()
        self.assertEqual(engine.signal(signal["id"])["status"], "CANCELLED")
        market.now += 250
        market.bid, market.ask = 100.48, 100.49
        engine.tick()
        self.assertEqual(sum(s["action"] == "LONG" for s in engine.list_signals(symbol=SYMBOLS[0])), 1)
        self.assertEqual(engine.list_trades(), [])

    def test_virtual_fill_keeps_the_structural_stop_after_repricing(self):
        market = Feed()
        market.bid, market.ask = 100.48, 100.49
        engine = Engine(market, ":memory:", self.strategy, continuous=True, clock_ms=lambda: market.now)
        self.addCleanup(engine.close)
        engine.start_session()
        engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        market.now += 250
        market.bid, market.ask = 100.60, 100.61
        engine.tick()
        repriced = engine.signal(signal["id"])
        self.assertGreater(repriced["entry_low"], signal["entry_low"])
        trade = engine.confirm_entry(signal["id"])
        self.assertEqual(trade["stop_loss"], signal["stop_loss"])
        self.assertIsNone(trade["deadline_at"])
        self.assertEqual(trade["mode"], "paper")
