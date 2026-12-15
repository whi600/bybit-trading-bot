import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from terminal.engine import Decision, Engine, ProviderError, RecordNotFound, SyntheticProvider, TRADE_TABLE
from terminal.forecast import HORIZON_SECONDS


class Clock:
    def __init__(self):
        self.value = 1_800_000_000_000

    def __call__(self):
        return self.value

    def jump(self, milliseconds):
        self.value += milliseconds


class Market:
    def __init__(self, clock, source="replay"):
        self.clock = clock
        self.source = source
        self.fresh = True
        self.prices = {"BTCUSDT": 100.0, "ETHUSDT": 50.0}
        self.history = {symbol: [] for symbol in self.prices}

    def snapshot(self, symbol):
        value = self.prices[symbol]
        return {
            "symbol": symbol, "source": self.source, "ts": self.clock(), "price": value,
            "bid": value - 0.01, "ask": value + 0.01, "spread": 0.02, "fresh": self.fresh,
        }

    def health(self):
        return {"source": self.source, "status": self.source, "fresh": self.fresh}

    def quotes(self, symbol, since_ms, until_ms):
        return [quote for quote in self.history[symbol] if since_ms <= quote["ts"] <= until_ms]

    def quote(self, symbol, ts, midpoint, received_at=None):
        self.history[symbol].append({
            "ts": ts, "received_at": ts if received_at is None else received_at,
            "bid": midpoint - 0.01, "ask": midpoint + 0.01,
        })


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.market = Market(self.clock)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "terminal.sqlite3"
        self.engine = self.open_engine()
        self.addCleanup(lambda: self.engine.close())

    def open_engine(self, provider=None, *, synchronous=True, trade_horizon_seconds=None, close_on_net_profit=False):
        return Engine(self.market, self.db, provider, clock_ms=self.clock, synchronous_provider=synchronous,
                      trade_horizon_seconds=trade_horizon_seconds, close_on_net_profit=close_on_net_profit)

    def start_signals(self):
        session = self.engine.start_session()
        self.engine.tick()
        signals = {signal["symbol"]: signal for signal in self.engine.list_signals(session["id"])}
        return session, signals

    def test_pair_cadence_pause_resume_and_session_expiry(self):
        session, signals = self.start_signals()
        self.assertEqual({symbol: item["action"] for symbol, item in signals.items()},
                         {"BTCUSDT": "LONG", "ETHUSDT": "SHORT"})
        with self.assertRaises(RecordNotFound):
            self.engine.pause_session("different-id")
        self.assertEqual(self.engine.pause_session(session["id"])["status"], "PAUSED")
        self.assertEqual(self.engine.signal(signals["BTCUSDT"]["id"])["status"], "CANCELLED")
        self.clock.jump(60_000)
        self.engine.tick()
        self.assertEqual(len(self.engine.list_signals()), 2)
        resumed = self.engine.resume_session(session["id"])
        self.assertEqual(resumed["next_cycle_at"], session["started_at"] + 120_000)
        self.clock.jump(60_000)
        self.market.prices["BTCUSDT"] = 101.0
        self.engine.tick()
        self.engine.tick()
        self.assertEqual(len(self.engine.list_signals()), 4)
        self.assertEqual(self.engine.session(session["id"])["cycle_count"], 2)
        self.clock.value = session["ends_at"]
        self.engine.tick()
        self.assertEqual(self.engine.status()["status"], "STOPPED")
        self.assertEqual(self.engine.session(session["id"])["ended_at"], session["ends_at"])

    def test_capital_edit_replaces_old_plan_and_survives_restart(self):
        session, signals = self.start_signals()
        prior_id = signals["BTCUSDT"]["id"]
        capital = self.engine.update_capital("50", 10)
        self.assertEqual(capital["balance_usdt"], 50)
        self.assertLess(capital["max_notional_usdt"], 500)
        self.assertEqual(self.engine.signal(prior_id)["status"], "CANCELLED")
        self.engine.stop_session(session["id"])
        self.engine.close()
        self.engine = self.open_engine()
        self.assertEqual(self.engine.capital_view(), capital)
        _, signals = self.start_signals()
        planned = signals["BTCUSDT"]
        self.assertEqual(planned["leverage"], 10)
        self.assertTrue(480 < planned["notional_usdt"] < 500)
        self.assertLessEqual(planned["reserved_usdt"], 50)
        trade = self.engine.confirm_entry(planned["id"])
        self.assertEqual(trade["leverage"], 10)
        self.assertGreater(trade["close_fee_reserve"], 0)
        self.assertGreaterEqual(self.engine.paper.wallet()["available"], 0)
        with self.assertRaisesRegex(ValueError, "закройте позиции"):
            self.engine.update_capital(60, 10)
        self.engine.update_capital(50, 5)
        self.assertEqual(self.engine.list_trades()[0]["leverage"], 10)

    def test_full_session_runs_45_pairs(self):
        session = self.engine.start_session()
        for _ in range(45):
            self.engine.tick()
            self.clock.jump(120_000)
        self.engine.tick()
        self.assertEqual(self.engine.session(session["id"])["cycle_count"], 45)
        self.assertEqual(self.engine.stats(session["id"])["signals"], 90)
        self.assertEqual(self.engine.status()["status"], "STOPPED")
        report = self.engine.session_report(session["id"])
        self.assertEqual(report["session"]["id"], session["id"])
        self.assertEqual(report["stats"]["signals"], len(report["signals"]))

    def test_wait_decision_keeps_knowledge_evidence_in_journal(self):
        class Provider:
            name = "test-model"

            def decide(self, snapshots):
                return {symbol: Decision("WAIT", "Спред вырос", evidence=("book-spread",),
                                         model_version="test-model", knowledge_version="test-knowledge")
                        for symbol in snapshots}

        self.engine.close()
        self.engine = self.open_engine(Provider())
        _, signals = self.start_signals()
        for signal in signals.values():
            self.assertEqual(signal["evidence"], ["book-spread"])
            self.assertEqual(signal["knowledge_version"], "test-knowledge")

    def test_manual_confirmation_deduplicates_and_cancels_other_entry(self):
        _, signals = self.start_signals()
        uid = signals["BTCUSDT"]["id"]
        with self.assertRaises(ValueError):
            self.engine.confirm_entry(uid, True)
        with self.assertRaises(ValueError):
            self.engine.confirm_entry(uid, "NaN")
        with self.assertRaises(ValueError):
            self.engine.confirm_entry(uid, "140")
        self.assertFalse(self.engine.signal(uid)["user_confirmed"])
        self.clock.jump(1000)
        trade = self.engine.confirm_entry(uid, "100.02")
        self.assertEqual(trade["entry_price"], 100.02)
        self.assertIsNone(trade["deadline_at"])
        self.assertEqual(trade["mode"], "paper")
        confirmed_at = self.clock()
        self.clock.jump(1000)
        self.assertEqual(self.engine.confirm_entry(uid)["id"], trade["id"])
        self.assertTrue(self.engine.signal(uid)["user_confirmed"])
        self.assertEqual(self.engine.signal(uid)["confirmed_at"], confirmed_at)
        self.assertEqual(self.engine.signal(signals["ETHUSDT"]["id"])["status"], "CANCELLED")
        self.assertFalse(self.engine.signal(signals["ETHUSDT"]["id"])["user_confirmed"])
        with self.assertRaises(ValueError):
            self.engine.confirm_entry(signals["ETHUSDT"]["id"])
        closed = self.engine.close_trade(trade["id"])
        self.assertEqual(closed["close_reason"], "MANUAL")
        self.assertGreater(closed["fees"], 1)
        self.assertEqual(len(self.engine.list_trades()), 1)

    def test_confirmed_journal_includes_legacy_approvals_before_applying_limit(self):
        session, _ = self.start_signals()
        clock = self.clock()
        with self.engine._db:
            self.engine._db.executemany(
                "INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("legacy-filled", session["id"], "BTCUSDT", 11, "LONG", "CONFIRMED", clock-4000, clock, "{}"),
                    ("legacy-expired", session["id"], "BTCUSDT", 12, "LONG", "EXPIRED", clock-3000, clock,
                     '{"limit_state":"QUEUED"}'),
                    ("legacy-cancelled", session["id"], "BTCUSDT", 13, "LONG", "CANCELLED", clock-2000, clock,
                     '{"limit_state":"RESTING"}'),
                    ("unapproved", session["id"], "BTCUSDT", 14, "LONG", "CANCELLED", clock+1000, clock+2000, "{}"),
                ],
            )
        self.assertEqual(self.engine.list_signals(session["id"], "BTCUSDT", 1)[0]["id"], "unapproved")
        approvals = self.engine.list_signals(session["id"], "BTCUSDT", 3, action="LONG", confirmed_only=True)
        self.assertEqual([row["id"] for row in approvals], ["legacy-cancelled", "legacy-expired", "legacy-filled"])
        self.assertTrue(all(row["user_confirmed"] and "confirmed_at" not in row for row in approvals))
        self.assertEqual(self.engine.list_signals(session["id"], "BTCUSDT", 1, action="WAIT", confirmed_only=True), [])

    def test_position_survives_an_hour_and_session_end_then_takes_profit(self):
        _, signals = self.start_signals()
        trade = self.engine.confirm_entry(signals["BTCUSDT"]["id"])
        self.clock.jump(3_601_000)
        self.market.quote("BTCUSDT", self.clock(), 100.12)
        self.engine.tick()
        self.assertEqual(self.engine.list_trades()[0]["status"], "OPEN")
        self.engine.stop_session()
        self.clock.jump(2_000)
        self.market.quote("BTCUSDT", self.clock(), trade["take_profit"] + 0.02)
        self.engine.tick()
        closed = self.engine.list_trades()[0]
        self.assertEqual(closed["close_reason"], "TP")
        self.assertEqual(closed["exit_quote_at"], self.clock())
        self.assertTrue(closed["coverage_gap"])
        self.assertAlmostEqual(closed["pnl_net"], closed["pnl_gross"] - closed["fees"] - closed["slippage_cost"] - closed["spread_cost"], places=8)
        self.assertEqual(self.engine.stats()["closed_trades"], 1)

    def test_stop_loss_is_causal_even_if_trade_update_is_delayed(self):
        _, signals = self.start_signals()
        trade = self.engine.confirm_entry(signals["ETHUSDT"]["id"])
        triggered_at = trade["opened_at"] + 1_500
        self.market.quote("ETHUSDT", triggered_at + 1000, trade["take_profit"] - 0.02)
        self.market.quote("ETHUSDT", triggered_at, trade["stop_loss"] + 0.10)
        self.clock.jump(3_000)
        self.engine.tick()
        closed = self.engine.list_trades()[0]
        self.assertEqual(closed["close_reason"], "SL")
        self.assertEqual(closed["closed_at"], triggered_at)
        self.assertLess(closed["pnl_net"], 0)
        self.assertFalse(closed["coverage_gap"])

    def test_timed_exit_counts_from_confirmed_entry_and_uses_first_post_deadline_quote(self):
        for minutes in (10, 20):
            with self.subTest(minutes=minutes):
                self.engine.close()
                self.engine = self.open_engine(trade_horizon_seconds=minutes * 60)
                session, signals = self.start_signals()
                self.clock.jump(15_000)
                trade = self.engine.confirm_entry(signals["BTCUSDT"]["id"])
                deadline = self.clock() + minutes * 60_000
                self.assertEqual(trade["deadline_at"], deadline)
                self.assertNotEqual(deadline, session["started_at"] + minutes * 60_000)
                self.engine.stop_session()
                self.market.quote("BTCUSDT", deadline - 100, 100.0)
                self.market.quote("BTCUSDT", deadline + 100, 100.1)
                self.market.quote("BTCUSDT", deadline + 200, 100.2)
                self.clock.value = deadline + 1_000
                self.engine.tick()
                closed = self.engine.list_trades()[0]
                self.assertEqual(closed["status"], "CLOSED")
                self.assertEqual(closed["close_reason"], "TIME")
                self.assertEqual(closed["exit_quote_at"], deadline + 100)
                self.assertAlmostEqual(closed["exit_price"], 100.09 * .9999)

    def test_timed_exit_never_uses_a_quote_beyond_allowed_window(self):
        self.engine.close()
        self.engine = self.open_engine(trade_horizon_seconds=600)
        _, signals = self.start_signals()
        trade = self.engine.confirm_entry(signals["ETHUSDT"]["id"])
        self.engine.stop_session()
        deadline = trade["deadline_at"]
        self.market.quote("ETHUSDT", deadline + 5_001, 49.9)
        self.clock.value = deadline + 16_000
        self.engine.tick()
        self.assertIsNone(self.engine.list_trades()[0]["pnl_net"])
        self.assertEqual(self.engine.list_trades()[0]["close_reason"], "NO_QUOTE")

    def test_net_profit_exit_uses_first_quote_that_covers_both_sides_costs(self):
        for symbol, small, positive, later in (("BTCUSDT", 100.08, 100.19, 100.27),
                                                ("ETHUSDT", 49.97, 49.90, 49.84)):
            with self.subTest(symbol=symbol):
                self.engine.close()
                self.engine = self.open_engine(trade_horizon_seconds=600, close_on_net_profit=True)
                _, signals = self.start_signals()
                trade = self.engine.confirm_entry(signals[symbol]["id"])
                self.engine.stop_session()
                start = self.clock()
                self.market.quote(symbol, start + 1_000, small)
                self.clock.value = start + 1_500
                self.engine.tick()
                self.assertEqual(self.engine._trade(trade["id"])["status"], "OPEN")
                self.market.quote(symbol, start + 2_000, positive)
                self.market.quote(symbol, start + 2_500, later)
                self.clock.value = start + 3_000
                self.engine.tick()
                closed = self.engine._trade(trade["id"])
                self.assertEqual(closed["close_reason"], "NET_PROFIT")
                self.assertEqual(closed["exit_quote_at"], start + 2_000)
                self.assertGreater(closed["pnl_net"], 0)
                self.assertAlmostEqual(closed["pnl_net"], closed["pnl_gross"] - closed["fees"] -
                                       closed["slippage_cost"] - closed["spread_cost"], places=8)

    def test_open_trade_survives_restart_and_missing_quotes_then_closes_manually(self):
        session, signals = self.start_signals()
        trade = self.engine.confirm_entry(signals["BTCUSDT"]["id"])
        self.engine.close()
        self.clock.jump(320_000)
        self.market.fresh = False
        self.engine = self.open_engine()
        self.engine.tick()
        opened = self.engine.list_trades(session["id"])[0]
        self.assertEqual(opened["status"], "OPEN")
        self.assertTrue(opened["coverage_gap"])
        with self.assertRaisesRegex(ValueError, "актуальная котировка"):
            self.engine.close_trade(trade["id"])
        self.market.fresh = True
        closed = self.engine.close_trade(trade["id"])
        self.assertEqual(closed["close_reason"], "MANUAL")
        self.assertEqual(self.engine.confirm_entry(signals["BTCUSDT"]["id"])["id"], trade["id"])
        self.assertEqual(self.engine.stats(session["id"])["settled_trades"], 1)

    def test_old_journal_keeps_history_and_migrates_open_positions(self):
        session, signals = self.start_signals()
        earlier = self.engine.confirm_entry(signals["BTCUSDT"]["id"])
        self.engine.close_trade(earlier["id"])
        self.clock.jump(120_000)
        self.market.prices["BTCUSDT"] += 1
        self.engine.tick()
        signal = self.engine.list_signals(session["id"], symbol="BTCUSDT")[0]
        position = self.engine.confirm_entry(signal["id"])
        self.engine.close()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("ALTER TABLE trades RENAME TO modern")
            db.execute(TRADE_TABLE.replace("deadline_at INTEGER,", "deadline_at INTEGER NOT NULL,"))
            db.execute("UPDATE modern SET deadline_at=opened_at+300000")
            db.execute("UPDATE modern SET details=json_set(details,'$.close_reason','TIME') WHERE status='CLOSED'")
            db.execute("INSERT INTO trades SELECT * FROM modern ORDER BY rowid")
            db.execute("DROP TABLE modern")
        self.clock.jump(360_000)
        self.engine = self.open_engine()
        self.engine.tick()
        current, old = self.engine.list_trades()
        self.assertEqual(current["id"], position["id"])
        self.assertIsNone(current["deadline_at"])
        self.assertEqual(current["status"], "OPEN")
        self.assertEqual(old["id"], earlier["id"])
        self.assertEqual(old["close_reason"], "TIME")
        self.assertEqual(old["deadline_at"], old["opened_at"] + 300_000)

    def test_live_waits_without_provider(self):
        self.engine.close()
        self.market.source = "bybit"
        self.engine = self.open_engine()
        _, signals = self.start_signals()
        self.assertEqual(self.engine.status()["status"], "DEGRADED")
        self.assertTrue(all(signal["risk_flags"] == ["PROVIDER_OFFLINE"] for signal in signals.values()))

    def test_revalidates_active_signal_if_price_moves(self):
        _, signals = self.start_signals()
        self.market.prices["BTCUSDT"] += 0.5
        self.engine.tick()
        signal = self.engine.signal(signals["BTCUSDT"]["id"])
        self.assertEqual(signal["status"], "CANCELLED")
        self.assertIn("0,175%", signal["cancellation_reason"])

    def test_small_price_move_replans_both_directions_without_extending_signal(self):
        _, signals = self.start_signals()
        self.clock.jump(30_000)
        self.market.prices["BTCUSDT"] = 100.16
        self.market.prices["ETHUSDT"] = 49.92
        self.engine.tick()
        for symbol, original in signals.items():
            signal = self.engine.signal(original["id"])
            self.assertEqual(signal["status"], "ACTIVE")
            self.assertEqual(signal["expires_at"], original["expires_at"])
            self.assertNotEqual(signal["stop_loss"], original["stop_loss"])
            self.assertGreaterEqual(signal["reward_risk"], 3)
        self.market.prices["BTCUSDT"] = 100.18
        with self.assertRaisesRegex(ValueError, "0,175%"):
            self.engine.confirm_entry(signals["BTCUSDT"]["id"])

    def test_model_direction_is_planned_after_latency_and_preserves_original_forecast(self):
        clock, market = self.clock, self.market

        class DelayedForecast:
            name = "delayed-forecast"

            def decide(self, snapshots):
                clock.jump(35_000)
                market.prices.update(BTCUSDT=100.16, ETHUSDT=49.92)
                return {
                    "BTCUSDT": Decision("LONG", "Рост", probability_up=.5, probability_down=.5,
                                        expected_return_bps=.2),
                    "ETHUSDT": Decision("SHORT", "Падение", probability_up=.25, probability_down=.75,
                                        expected_return_bps=-.2, evidence_valid=False),
                }

        self.engine.close()
        self.engine = self.open_engine(DelayedForecast())
        trade_start = self.clock()
        _, signals = self.start_signals()
        btc, eth = signals["BTCUSDT"], signals["ETHUSDT"]
        self.assertEqual(btc["latency_ms"], 35_000)
        self.assertEqual(btc["action"], "LONG")
        self.assertEqual(btc["forecast"]["observed_at"], trade_start)
        self.assertEqual(btc["forecast"]["model_direction"], "LONG")
        self.assertEqual(btc["forecast"]["reference_mid"], "100.00")
        self.assertGreater(btc["entry_low"], 100)
        self.assertEqual(eth["risk_flags"], ["EVIDENCE_UNVERIFIED"])
        self.assertEqual(eth["forecast"]["probability_down"], .75)
        clock.jump(1000)
        self.assertEqual(self.engine.confirm_entry(btc["id"])["action"], "LONG")

    def test_model_can_change_direction_on_next_cycle(self):
        class ChangingForecast:
            name = "changing-forecast"
            rounds = 0

            def decide(self, snapshots):
                self.rounds += 1
                action = "LONG" if self.rounds == 1 else "SHORT"
                return {symbol: Decision(action, "Выбор модели", probability_up=.5, probability_down=.5,
                                         expected_return_bps=0) for symbol in snapshots}

        self.engine.close()
        self.engine = self.open_engine(ChangingForecast())
        session, first = self.start_signals()
        self.assertEqual(first["BTCUSDT"]["action"], "LONG")
        self.clock.jump(120_000)
        self.engine.tick()
        current = self.engine.list_signals(session["id"], symbol="BTCUSDT")[0]
        self.assertEqual(current["action"], "SHORT")
        self.assertEqual(current["risk_flags"], [])

    def test_model_forecasts_are_scored_even_when_execution_is_blocked(self):
        class Provider:
            name = model_version = "graded-test"
            prompt_version = 7
            knowledge_version = "cards-test"

            def __init__(self):
                self.snapshots = None

            def decide(self, snapshots):
                self.snapshots = snapshots
                return {symbol: Decision("LONG", "Направление по снимку", probability_up=.7, facts_valid=False,
                                         probability_down=.3, expected_return_bps=2,
                                         model_version=self.model_version, knowledge_version=self.knowledge_version,
                                         prompt_version=self.prompt_version) for symbol in snapshots}

        self.engine.close()
        provider = Provider()
        self.engine = self.open_engine(provider)
        session, signals = self.start_signals()
        observed = self.clock()
        self.assertEqual(signals["BTCUSDT"]["action"], "WAIT")
        self.assertEqual(signals["BTCUSDT"]["risk_flags"], ["FACTS_UNVERIFIED"])
        self.assertEqual(signals["BTCUSDT"]["forecast"]["model_direction"], "LONG")
        self.assertEqual(signals["BTCUSDT"]["forecast"]["reference_mid"], "100.00")
        self.assertNotIn("forecast_feedback", provider.snapshots["BTCUSDT"])
        target = observed + HORIZON_SECONDS * 1000
        self.market.quote("BTCUSDT", target - 1, 99)
        self.market.quote("BTCUSDT", target + 1, 101)
        self.market.quote("BTCUSDT", target + 2, 99)
        self.market.quote("ETHUSDT", target + 2, 50)
        self.clock.jump(HORIZON_SECONDS * 1000 + 60_000)
        self.engine.tick()
        result = self.engine.signal(signals["BTCUSDT"]["id"])["forecast"]
        self.assertEqual(result["outcome"], "UP")
        self.assertEqual(result["outcome_at"], target + 1)
        self.assertAlmostEqual(result["brier"], .09)
        self.assertEqual(self.engine.signal(signals["ETHUSDT"]["id"])["forecast"]["outcome"], "TIE")
        self.assertEqual(provider.snapshots["BTCUSDT"]["forecast_feedback"]["count"], 1)
        self.assertNotIn("forecast_feedback", provider.snapshots["ETHUSDT"])
        self.assertEqual(self.engine.stats(session["id"])["forecasts_scored"], 1)
        self.engine.stop_session()
        self.clock.jump(HORIZON_SECONDS * 1000 + 60_000)
        self.engine.tick()
        self.assertEqual(self.engine.stats()["forecasts_missing"], 2)

    def test_stale_snapshot_blocks_pair_without_calling_provider(self):
        self.market.fresh = False
        _, signals = self.start_signals()
        self.assertTrue(all(signal["risk_flags"] == ["MARKET_STALE"] for signal in signals.values()))

    def test_api_diagnostic_is_recorded_and_next_cycle_can_recover(self):
        class Provider(SyntheticProvider):
            called = False

            def decide(self, snapshots):
                if not self.called:
                    self.called = True
                    raise ProviderError("API оборвал ответ по лимиту токенов.")
                return super().decide(snapshots)

        self.engine.close()
        self.engine = self.open_engine(Provider())
        session, signals = self.start_signals()
        for signal in signals.values():
            self.assertEqual(signal["action"], "WAIT")
            self.assertEqual(signal["risk_flags"], ["PROVIDER_ERROR"])
            self.assertIn("лимиту токенов", signal["reason"])
        self.assertIn("лимиту токенов", self.engine.status()["provider"]["error"])
        self.clock.jump(120_000)
        self.engine.tick()
        self.assertIsNone(self.engine.status()["provider"]["error"])
        self.assertEqual({row["action"] for row in self.engine.list_signals(session["id"], limit=2)},
                         {"LONG", "SHORT"})

    def test_provider_timeout_cannot_publish_a_late_result(self):
        self.engine.close()
        release = threading.Event()
        started = threading.Event()
        self.addCleanup(release.set)

        class SlowProvider(SyntheticProvider):
            def decide(self, snapshots):
                started.set()
                release.wait(5)
                return super().decide(snapshots)

        self.engine = self.open_engine(SlowProvider(), synchronous=False)
        self.engine.start_session()
        self.engine.tick()
        self.assertTrue(started.wait(1))
        self.clock.jump(110_000)
        self.engine.tick()
        self.assertEqual(len(self.engine.list_signals()), 2)
        self.assertTrue(all(signal["risk_flags"] == ["TIMEOUT"] for signal in self.engine.list_signals()))
        release.set()
        stop_at = time.monotonic() + 0.5
        while not self.engine._inflight.done() and time.monotonic() < stop_at:
            time.sleep(0.001)
        self.engine.tick()
        self.assertEqual(len(self.engine.list_signals()), 2)
        self.assertTrue(all(signal["action"] == "WAIT" for signal in self.engine.list_signals()))


if __name__ == "__main__":
    unittest.main()
