from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from terminal.capital import CapitalSettings, Lot
from terminal.ema_chart import EmaChartStrategy
from terminal.ema_tape_study import describe_tape
from terminal.engine import Engine, SYMBOLS
from terminal.intraday import STEP, Pullback

AT = 1_800_000_000_000


class Market:
    def __init__(self):
        self.now = AT+10_000
        self.bars = [{"time": AT-i*STEP, "open": 100., "high": 101., "low": 99.,
                      "close": 100., "volume": 100., "confirmed": True} for i in range(750, 0, -1)]

    def health(self):
        return {"source": "bybit"}

    def instrument_lot(self, symbol):
        return Lot(Decimal(".001"), Decimal(".001"), Decimal("5"))

    def snapshot(self, symbol):
        return {"source": "bybit", "symbol": symbol, "ts": self.now, "exchange_ts": self.now,
                "snapshot_at_ms": self.now, "fresh": symbol == SYMBOLS[0], "bid": 100., "ask": 100.01,
                "next_funding_at_ms": AT+2_000_000}

    def price_action_snapshot(self, symbol, timeframes):
        return {**self.snapshot(symbol), "price_action_bars": {"5": self.bars}}


class EMAAssistantTests(TestCase):
    def test_profile_publishes_and_confirms_structural_paper_plan(self):
        market = Market()
        provider = EmaChartStrategy()
        engine = Engine(market, ":memory:", provider, clock_ms=lambda: market.now, continuous=True,
                        capital=CapitalSettings(), avoid_funding=True, trade_horizon_seconds=900)
        self.addCleanup(engine.close)
        setup = Pullback(AT, 1, 100., .01, 99.5)
        context = {"level": 99.55, "level_timeframe_minutes": 60, "candle": "rejection_wick",
                   "next_opposing_level": 101.}
        with (
            patch("terminal.ema_chart.pullbacks", return_value=[setup]),
            patch("terminal.ema_chart.chart_context", return_value=("ok", context)),
        ):
            engine.start_session()
            engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        self.assertEqual(signal["execution_profile"], "ema-chart")
        self.assertEqual(signal["status"], "ACTIVE")
        self.assertEqual(signal["expires_at"], AT+45_000)
        self.assertEqual(signal["stop_loss"], 99.5)
        self.assertLessEqual(signal["risk_usdt"], .5)
        self.assertGreater(signal["risk_usdt"], 0.4)
        self.assertLess(signal["reward_risk"], 1.)
        self.assertEqual(engine.settings()["signal_max_loss_usdt"], .5)
        self.assertEqual(float(engine.risk.max_trade_loss), 20.)
        trade = engine.confirm_entry(signal["id"])
        self.assertEqual(trade["mode"], "paper")
        self.assertEqual(trade["deadline_at"], market.now+900_000)
        self.assertLessEqual(trade["risk_usdt"], .5)
        self.assertEqual(trade["knowledge_context"]["level"], 99.55)

    def test_profile_skips_target_behind_level_and_incomplete_candle(self):
        market = Market()
        provider = EmaChartStrategy()
        engine = Engine(market, ":memory:", provider, clock_ms=lambda: market.now, continuous=True,
                        capital=CapitalSettings(), trade_horizon_seconds=900)
        self.addCleanup(engine.close)
        snapshot = market.price_action_snapshot(SYMBOLS[0], provider.timeframes)
        market.bars[-1]["confirmed"] = False
        self.assertEqual(provider.decide({SYMBOLS[0]: snapshot})[SYMBOLS[0]].action, "WAIT")
        market.bars[-1]["confirmed"] = True
        setup = Pullback(AT, 1, 100., .01, 99.5)
        context = {"level": 99.55, "level_timeframe_minutes": 15, "candle": "rejection_wick",
                   "next_opposing_level": 100.1}
        with (
            patch("terminal.ema_chart.pullbacks", return_value=[setup]),
            patch("terminal.ema_chart.chart_context", return_value=("ok", context)),
        ):
            engine.start_session()
            engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        self.assertEqual(signal["action"], "WAIT")
        self.assertIn("ближайшим встречным уровнем", signal["reason"])

    def test_tape_never_uses_last_second_or_post_decision_trades(self):
        signal = SimpleNamespace(at=AT, side=1, level=100., tolerance=.2)
        prints = [(AT-60_000+i, -1, 1., 100.) for i in range(20)]
        prints += [(AT-29_000+i, 1, 1., 100.5) for i in range(20)]
        prints += [(AT-999, -1, 1000., 95.), (AT+1, -1, 1000., 90.)]
        features = describe_tape(signal, prints)
        self.assertTrue(features["near_level_absorption"])
        self.assertTrue(features["flow_reversal"])
        self.assertEqual(features["near_flow"], -1.)
        self.assertEqual(features["after_flow"], 1.)
