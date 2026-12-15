from datetime import datetime, UTC
import unittest

from terminal.capital import CapitalSettings
from terminal.engine import Decision, Engine
from terminal.price_action import (
    MINUTE, TIMEFRAMES, PriceActionStrategy, confirmed_points, direction, ny_session, risk_settings, swings,
)
from terminal.price_action_history import PlanningMarket, Portfolio

AT = 1_792_000_800_000
AT -= AT % (15 * MINUTE)


def candles(interval):
    count = TIMEFRAMES[interval]
    step = int(interval) * MINUTE
    return [{"time": AT - (count - i) * step, "open": 100., "high": 101., "low": 99.,
             "close": 100., "volume": 100., "confirmed": True} for i in range(count)]


def windows():
    return {interval: candles(interval) for interval in TIMEFRAMES}


def diagonal():
    history = windows()
    bars = history["1"]
    bars[43]["high"] = 106.
    bars[51]["high"] = 104.
    bars[61].update(high=103., close=102.4, volume=160.)
    bars[62].update(open=101.4, low=101.1, high=101.6, close=101.3)
    bars[63].update(open=101.3, low=101.2, high=102.3, close=102.)
    return history


def reversal():
    history = windows()
    bars = history["1"]
    for index, extreme, value in ((43, "high", 107.), (50, "high", 105.), (46, "low", 97.), (54, "low", 96.)):
        bars[index][extreme] = value
    bars[59].update(high=106., close=105.8, volume=170.)
    bars[60].update(open=105.8, low=105.2, high=106.4, close=106.2)
    for bar in bars[61:]:
        bar.update(open=106.2, low=105.5, high=107., close=106.4)
    return history


def quote(bid, ask, at=AT):
    return {"fresh": True, "bid": bid, "ask": ask, "ts": at, "exchange_ts": at, "snapshot_at_ms": at,
            "price": (bid + ask)/2, "source": "replay"}


class PriceActionTests(unittest.TestCase):
    def test_trailing_stop_keeps_target_and_ratchets_on_both_sides(self):
        engine = Engine(PlanningMarket(), ":memory:", risk=risk_settings())
        self.addCleanup(engine.close)
        symbol = "ETHUSDT"
        for rule in ("target-third", "move-third"):
            for side in (-1, 1):
                with self.subTest(rule=rule, side=side):
                    portfolio = Portfolio(engine, {symbol: []}, AT + 15 * MINUTE, None, trail=rule)
                    action = "LONG" if side == 1 else "SHORT"
                    self.assertTrue(portfolio.try_entry(symbol, Decision(action, "Тест", stop_loss=100.-side*1.5),
                                                        AT, 99.99, 100.01))
                    pos = portfolio.position
                    initial, entry, target = pos["initial_stop"], pos["entry"], pos["target"]
                    distance = abs(target - entry)

                    def tick(offset, progress):
                        observed = entry + side * progress
                        bid, ask = (observed, observed+.02) if side == 1 else (observed-.02, observed)
                        portfolio.tick(symbol, AT+offset, bid, ask)

                    tick(2000, distance/4)
                    self.assertEqual(pos["stop"], initial)
                    tick(4000, distance/2)
                    trail = pos["stop"]
                    expected = distance/6 if rule == "target-third" else distance/3
                    self.assertAlmostEqual(side*(trail-entry), expected)
                    tick(6000, distance*.4)
                    self.assertEqual(pos["stop"], trail)
                    self.assertEqual(pos["target"], target)
                    tick(8000, expected*.9)
                    trade, = portfolio.trades
                    self.assertEqual(trade["reason"], "TRAIL")
                    self.assertEqual(trade["target"], target)

    def test_minute_high_tightens_stop_only_for_the_following_bar(self):
        engine = Engine(PlanningMarket(), ":memory:", risk=risk_settings())
        self.addCleanup(engine.close)
        symbol = "ETHUSDT"
        portfolio = Portfolio(engine, {symbol: []}, AT + 15 * MINUTE, None, trail="move-third")
        self.assertTrue(portfolio.try_entry(symbol, Decision("LONG", "Тест", stop_loss=98.5), AT, 99.99, 100.01))
        pos = portfolio.position
        entry, target = pos["entry"], pos["target"]
        high = entry + (target-entry)/2
        portfolio.bar(AT, {"open": entry, "high": high, "low": entry-.10, "close": entry+.10}, 0.)
        self.assertFalse(portfolio.trades)
        self.assertEqual(pos["trail_activated_at"], AT + MINUTE)
        portfolio.bar(AT + MINUTE, {"open": entry+.10, "high": high, "low": entry-.10, "close": entry+.10}, 0.)
        trade, = portfolio.trades
        self.assertEqual(trade["reason"], "TRAIL")
        self.assertLess(trade["exit_price"], pos["stop"])

    def test_replay_without_timeout_keeps_position_and_charges_funding_once(self):
        funding_at = AT + 10 * MINUTE
        ending = AT + 12 * MINUTE
        symbol = "ETHUSDT"
        engine = Engine(PlanningMarket(), ":memory:", risk=risk_settings())
        self.addCleanup(engine.close)
        portfolio = Portfolio(engine, {symbol: [funding_at]}, ending, None,
                              {symbol: {funding_at: (.0001, 100.)}})
        self.assertTrue(portfolio.try_entry(symbol, Decision("LONG", "Тест", stop_loss=98.5), AT, 99.99, 100.01))
        candle = {"open": 100., "high": 100.2, "low": 99.9, "close": 100.1}
        for at in range(AT, ending, MINUTE):
            portfolio.bar(at, candle, 1.)
        self.assertIsNone(portfolio.position["deadline"])
        self.assertEqual(portfolio.trades, [])
        self.assertAlmostEqual(portfolio.position["funding_pnl"], -.01 * portfolio.position["quantity"])
        self.assertEqual(len(portfolio.position["funding_events"]), 1)
        summary = portfolio.summary()
        self.assertTrue(summary["open_at_end"])
        self.assertIsNotNone(summary["open_estimated_usdt"])

        portfolio.end = ending + MINUTE
        target = portfolio.position["target"]
        portfolio.bar(ending, {**candle, "high": target * 1.001}, 1.)
        trade, = portfolio.trades
        self.assertEqual(trade["reason"], "TP")
        self.assertGreater(trade["closed_at"] - trade["opened_at"], 5 * MINUTE)
        self.assertAlmostEqual(trade["net"], trade["gross"] - trade["fees"] - trade["spread_cost"]
                               - trade["slippage_cost"] + trade["funding_pnl"])

    def test_pivots_wait_for_three_right_closes_and_equal_high_does_not_count(self):
        bars = candles("1")
        bars[29]["high"] = 105.
        highs, lows = swings(bars, "1")
        self.assertEqual(len(highs), 1)
        at = bars[32]["time"] + MINUTE
        self.assertFalse(confirmed_points(highs, at - 1))
        self.assertEqual(confirmed_points(highs, at)[0].confirmed_at, at)
        self.assertEqual(direction(highs, lows), 0)
        bars[31]["high"] = 105.
        self.assertFalse(swings(bars, "1")[0])

    def test_diagonal_freezes_anchors_and_waits_for_confirmed_retest(self):
        history = diagonal()
        strategy = PriceActionStrategy(enabled=("S02",))
        setups, _ = strategy.scan("BTCUSDT", history, AT)
        self.assertEqual(len(setups), 1)
        setup = setups[0]
        self.assertEqual(setup.strategy, "S02")
        self.assertEqual([point.value for point in setup.anchors], [106., 104.])
        self.assertTrue(all(point.confirmed_at <= setup.event_at for point in setup.anchors))
        self.assertEqual(strategy.consider(setup, quote(101.98, 102.02)).action, "LONG")
        self.assertIsNone(strategy.consider(setup, quote(100.7, 100.8)))
        history["1"][-1]["confirmed"] = False
        self.assertEqual(strategy.scan("BTCUSDT", history, AT)[0], ())

    def test_choch_requires_closed_gap_and_executable_midpoint(self):
        history = reversal()
        strategy = PriceActionStrategy(enabled=("S04",))
        (setup,), _ = strategy.scan("ETHUSDT", history, AT)
        self.assertEqual(setup.zone, (101., 105.2))
        self.assertEqual(setup.event_at, history["1"][59]["time"])
        self.assertEqual(setup.formed_at, history["1"][60]["time"] + MINUTE)
        self.assertIsNone(strategy.consider(setup, quote(103.08, 103.1, setup.formed_at - 1)))
        self.assertIsNone(strategy.consider(setup, quote(106., 106.02)))
        self.assertEqual(strategy.consider(setup, quote(103.08, 103.1)).action, "LONG")
        history["1"][-1]["low"] = 100.
        self.assertFalse(strategy.scan("ETHUSDT", history, AT)[0])

    def test_ny_window_tracks_daylight_saving(self):
        stamp = lambda year, month, day, hour: int(datetime(year, month, day, hour, tzinfo=UTC).timestamp()*1000)
        self.assertTrue(ny_session(stamp(2026, 7, 7, 14)))
        self.assertFalse(ny_session(stamp(2026, 11, 17, 14)))
        self.assertTrue(ny_session(stamp(2026, 11, 17, 15)))

    def test_signal_runs_through_standard_engine_with_a_five_minute_deadline(self):
        class Market:
            def health(self):
                return {"source": "replay", "fresh": True}

            def snapshot(self, symbol):
                return {**quote(101.98, 102.02), "symbol": symbol}

            def price_action_snapshot(self, symbol, timeframes):
                return {**self.snapshot(symbol), "price_action_bars": diagonal() if symbol == "BTCUSDT" else windows()}

        engine = Engine(Market(), ":memory:", PriceActionStrategy(enabled=("S02",)), clock_ms=lambda: AT,
                        capital=CapitalSettings(), risk=risk_settings(), continuous=True,
                        trade_horizon_seconds=300, strict_trade_deadline=True)
        try:
            session = engine.start_session()
            engine.tick()
            signal = next(row for row in engine.list_signals(session["id"]) if row["symbol"] == "BTCUSDT")
            self.assertEqual(signal["status"], "ACTIVE")
            self.assertEqual(signal["knowledge_context"]["scenario"], "S02")
            self.assertNotIn("price_action_bars", signal["snapshot"])
            trade = engine.confirm_entry(signal["id"])
            self.assertEqual(trade["deadline_at"] - trade["opened_at"], 5 * MINUTE)
            self.assertEqual(trade["mode"], "paper")
        finally:
            engine.close()
