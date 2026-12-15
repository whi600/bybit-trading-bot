import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from terminal.capital import CapitalSettings, Lot
from terminal.engine import Engine, RiskSettings, SYMBOLS
from terminal.experience import ScenarioBook, study
from terminal.knowledge_trial import HORIZON_SECONDS, TRADE_LIMIT, Trial
from terminal.overnight_score import HORIZON_SECONDS as OVERNIGHT_HORIZON, Scorebook, simulate
from terminal.profit_goal import TargetScore
from terminal.strategy import PythonStrategy

STEP = 300_000
START = 1_800_000_000_000


class PaperFeed:
    def __init__(self):
        self.now = START
        self.candle_end = START
        self.bid, self.ask = 100.48, 100.49
        self.funding_at = START + 10_000_000
        self.fresh = True

    def health(self):
        return {"source": "bybit", "status": "live" if self.fresh else "stale", "fresh": self.fresh}

    def instrument_lot(self, symbol):
        return Lot(Decimal("0.01"), Decimal("0.01"), Decimal("5"))

    def snapshot(self, symbol):
        return {"symbol": symbol, "source": "bybit", "fresh": self.fresh and symbol == SYMBOLS[0],
                "ts": self.now, "exchange_ts": self.now, "snapshot_at_ms": self.now,
                "bid": self.bid, "ask": self.ask, "next_funding_at_ms": self.funding_at}

    def strategy_snapshot(self, symbol, window_size):
        bars = [
            {"time": at, "open": 100, "high": 100.3, "low": 99.7, "close": 100, "volume": 10, "confirmed": True}
            for at in range(self.candle_end - window_size * STEP, self.candle_end, STEP)
        ]
        bars[-1].update(open=100.2, high=100.65, low=100.1, close=100.5, volume=20)
        return {**self.snapshot(symbol), "strategy_bars": bars}


class ExperienceTest(unittest.TestCase):
    def setUp(self):
        self.feed = PaperFeed()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "journal.sqlite3"

    def open_engine(self):
        engine = Engine(self.feed, self.path, PythonStrategy(), clock_ms=lambda: self.feed.now, continuous=True,
                        trade_horizon_seconds=HORIZON_SECONDS, capital=CapitalSettings(), trade_limit=TRADE_LIMIT,
                        avoid_funding=True, trail_profit_third=True)
        self.addCleanup(engine.close)
        return engine

    def test_complete_eight_and_resume_without_ninth(self):
        engine = self.open_engine()
        trial = Trial(self.feed, engine)
        self.assertEqual(trial.step(), "SCANNING")
        for index in range(TRADE_LIMIT):
            self.feed.now = self.feed.candle_end = START + index * STEP
            self.feed.bid, self.feed.ask = 100.48, 100.49
            engine.tick()
            self.assertEqual(trial.step(), "TRACKING")
            opened = engine.list_trades()[0]
            self.assertEqual(opened["status"], "OPEN")
            self.assertEqual(opened["leverage"], 10)
            if index == 0:
                self.assertLess(opened["notional"], 500)
            self.assertEqual(opened["knowledge_context"]["scenario"], "breakout")
            self.assertTrue(opened["knowledge_context"]["example_ids"])
            self.assertEqual(trial.step(), "TRACKING")
            self.feed.now += 1000
            self.feed.bid = 100.92 if index % 2 == 0 else 100.20
            self.feed.ask = self.feed.bid + 0.01
            engine.tick()
        self.assertEqual(trial.step(), "COMPLETE")
        report = trial.report("COMPLETE", "synthetic")
        self.assertEqual((report["opened"], report["closed"], report["wins"]), (8, 8, 4))
        self.assertEqual(Counter(trade["close_reason"] for trade in report["trades"]), {"COST_TARGET": 4, "SL": 4})
        self.assertEqual(report["knowledge"]["summaries"][0]["total"], 8)
        self.assertEqual(
            {row["driver"]: row["total"] for row in report["knowledge"]["review_summary"]},
            {"favorable_move": 4, "adverse_move": 4},
        )
        self.assertTrue(all(t["post_trade_review"]["worked"] for t in report["trades"]))
        self.assertTrue(all(t["post_trade_review"]["review"] for t in report["trades"] if t["pnl_net"] < 0))
        self.assertFalse(any(item["verified"] for item in report["knowledge"]["patterns"]))
        engine.close()
        engine = self.open_engine()
        self.assertEqual(Trial(self.feed, engine).step(), "COMPLETE")
        engine.start_session()
        self.feed.now = self.feed.candle_end = START + 8 * STEP
        self.feed.bid, self.feed.ask = 100.48, 100.49
        engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        self.assertIn("Достигнут лимит", signal["reason"])
        self.assertEqual(engine.experience_report()["summaries"][0]["total"], 8)
        self.assertEqual(len(engine.list_trades()), 8)

    def test_funding_invalidated_exit_and_peak_pullback(self):
        engine = self.open_engine()
        trial = Trial(self.feed, engine)
        self.feed.funding_at = START + 1000
        trial.step()
        engine.tick()
        self.assertEqual(trial.step(), "SCANNING")
        self.assertEqual(len(trial.rejections), 1)
        self.assertEqual(engine.list_trades(), [])
        self.feed.funding_at = START + 10_000_000
        self.assertEqual(trial.step(), "TRACKING")
        self.feed.now += 1000
        self.feed.bid, self.feed.ask = 100.69, 100.70
        engine.tick()
        self.assertGreater(engine.list_trades()[0]["peak_net"], 0)
        self.assertEqual(engine.list_trades()[0]["status"], "OPEN")
        self.feed.now += 1000
        self.feed.bid, self.feed.ask = 100.64, 100.65
        engine.tick()
        trade = engine.list_trades()[0]
        self.assertEqual(trade["close_reason"], "PROFIT_PULLBACK")
        self.assertGreater(trade["pnl_net"], 0)
        self.assertEqual(trade["closed_at"], self.feed.now)

    def test_unpriced_outcome_is_saved_but_excluded_from_learning(self):
        engine = self.open_engine()
        trial = Trial(self.feed, engine)
        trial.step()
        engine.tick()
        self.assertEqual(trial.step(), "TRACKING")
        self.feed.fresh = False
        self.feed.now += (HORIZON_SECONDS + 20) * 1000
        engine.tick()
        report = trial.report(trial.step(), "synthetic")
        self.assertEqual((report["closed"], report["scored"], report["incomplete"]), (1, 0, 1))
        self.assertEqual(report["trades"][0]["close_reason"], "NO_QUOTE")
        self.assertEqual(report["trades"][0]["post_trade_review"]["result"], "unpriced")
        self.assertEqual(report["knowledge"]["summaries"][0]["eligible"], 0)

    def test_backfills_cost_and_exit_explanations_in_existing_journal(self):
        engine = self.open_engine()
        trial = Trial(self.feed, engine)
        trial.step()
        engine.tick()
        self.assertEqual(trial.step(), "TRACKING")
        for bid in (100.65, 100.55):
            self.feed.now += 1000
            self.feed.bid, self.feed.ask = bid, bid + 0.01
            engine.tick()
        closed = engine.list_trades()[0]
        self.assertEqual(closed["close_reason"], "PROFIT_PULLBACK")
        analysis = closed["post_trade_review"]
        self.assertEqual(analysis["driver"], "costs_absorbed_move")
        self.assertIn("trailing_exit_lost_profit", [item["code"] for item in analysis["review"]])
        self.assertGreater(analysis["facts"]["observed_best_net_usdt"], 0)
        with engine._db:
            engine._db.execute("UPDATE trades SET details=json_remove(details,'$.post_trade_review')")
            engine._db.execute("UPDATE trade_experience SET outcome=json_remove(outcome,'$.post_trade_review')")
        engine.close()
        engine = self.open_engine()
        self.assertEqual(engine.list_trades()[0]["post_trade_review"], analysis)
        self.assertEqual(engine.experience_report()["review_summary"],
                         [{"result": "loss", "driver": "costs_absorbed_move", "total": 1}])

    def test_pattern_needs_independent_later_confirmation(self):
        rows = []
        for index in range(66):
            opened = START + index * 3 * STEP
            rows.append(dict(opened_at=opened, closed_at=opened + 500,
                             context=json.dumps({"factors": {"volume_above_1_5": bool(index % 2)}}),
                             pnl_bps=7 if index % 2 else -1))
        self.assertFalse(study(rows[:8], "volume_above_1_5")[0])
        accepted, details = study(rows, "volume_above_1_5")
        self.assertTrue(accepted)
        self.assertEqual(details["holdout"]["with_factor"], 11)
        for row in rows[44:]:
            row["pnl_bps"] *= -1
        self.assertFalse(study(rows, "volume_above_1_5")[0])

    def test_overnight_scores_entry_and_uses_only_pre_deadline_quotes(self):
        scorebook = Scorebook({"trained_until": "test", "groups": {
            "BTCUSDT/breakout/LONG": {"n": 60, "mean_bps": 8},
        }})
        end = START + OVERNIGHT_HORIZON * 1000 + 300_000
        engine = Engine(self.feed, self.path, PythonStrategy(), clock_ms=lambda: self.feed.now,
                        continuous=True, trade_horizon_seconds=OVERNIGHT_HORIZON, capital=CapitalSettings(),
                        entry_until_ms=end - OVERNIGHT_HORIZON * 1000, strict_trade_deadline=True,
                        signal_grader=scorebook)
        self.addCleanup(engine.close)
        trial = Trial(self.feed, engine, deadline=datetime.fromtimestamp(end / 1000, UTC), calibration={},
                      clock_ms=lambda: self.feed.now)
        self.assertEqual(trial.step(), "SCANNING")
        engine.tick()
        self.assertEqual(trial.step(), "TRACKING")
        opened = engine.list_trades()[0]
        self.assertGreaterEqual(opened["reward_risk"], 3)
        self.assertGreater(opened["entry_grade"]["estimated_net_usdt"], 0)
        self.assertEqual(opened["deadline_at"] - opened["opened_at"], 120 * 60_000)

        cutoff = opened["deadline_at"]
        last = {**self.feed.snapshot(SYMBOLS[0]), "ts": cutoff - 100, "received_at": cutoff - 50}
        late = {**last, "ts": cutoff, "received_at": cutoff + 50, "bid": 109, "ask": 109.01}
        self.feed.quotes = lambda symbol, first, until: [last, late]
        self.feed.now = cutoff + 100
        engine.tick()
        result = engine.list_trades()[0]
        self.assertEqual(result["close_reason"], "TIME")
        self.assertEqual(result["closed_at"], cutoff)
        self.assertEqual(result["exit_quote_at"], last["ts"])
        self.assertEqual(trial.step(), "WAITING_FOR_END")
        self.feed.now = end
        self.assertEqual(trial.step(), "COMPLETE")

    def test_overnight_records_rejection_and_blocks_new_entries_at_cutoff(self):
        scorebook = Scorebook({"trained_until": "test", "groups": {}})
        engine = Engine(self.feed, self.path, PythonStrategy(), clock_ms=lambda: self.feed.now,
                        continuous=True, entry_until_ms=START + STEP, signal_grader=scorebook)
        self.addCleanup(engine.close)
        engine.start_session()
        engine.tick()
        summary = engine.grade_summary()
        self.assertEqual(summary, [{"symbol": "BTCUSDT", "scenario": "breakout", "accepted": 0, "setups": 1}])
        self.assertEqual(engine.list_trades(), [])
        self.feed.now = self.feed.candle_end = START + STEP
        engine.tick()
        latest = engine.list_signals(symbol=SYMBOLS[0])[0]
        self.assertIn("Время новых входов завершено", latest["reason"])

    def test_target_floor_and_cost_coverage_are_calculated_after_sizing(self):
        risk = RiskSettings(min_target_usdt=3, min_target_cost_multiple=8)
        engine = Engine(self.feed, self.path, PythonStrategy(), continuous=True, risk=risk,
                        capital=CapitalSettings())
        self.addCleanup(engine.close)
        for action, direction in (("LONG", 1), ("SHORT", -1)):
            with self.subTest(action=action):
                quote = {"bid": 100.48, "ask": 100.49}
                stop = Decimal(str(100.485 - direction * 0.10))
                low, high, stop, ordinary = engine._plan_levels(action, quote, stop)
                target, (entry, _, ratio, qty, _) = engine._validate_with_target(
                    SYMBOLS[0], action, low, high, stop, ordinary, quote,
                )
                worst = high if direction > 0 else low
                slip, fee = risk.slippage_rate, risk.fee_rate
                fill = target * (1 - direction * slip)
                net = qty * (direction * (fill - worst) - fee * (worst + fill))
                bid, ask, mid = engine._quote_values(quote)
                required = max(Decimal(3), 8 * qty * worst * engine._quote_cost_rate(bid, ask, mid))
                self.assertGreaterEqual(net, required)
                self.assertGreaterEqual(ratio, 3)
                self.assertGreater(direction * (target - ordinary), 0)

    def test_target_scans_compare_reachability_and_positive_average(self):
        table = {"trained_until": "test", "target_groups": {
            "ETHUSDT/failed_breakout/LONG": {"samples": 80, "targets": {"80": [12, -5], "90": [2, -6]}},
        }}
        strict = TargetScore(table)
        experimental = TargetScore(table, reachability_only=True)
        args = ("ETHUSDT/failed_breakout/LONG", "unavailable")
        self.assertFalse(strict.estimate(*args, 78, 1)["accepted"])
        passed = experimental.estimate(*args, 78, 1)
        self.assertTrue(passed["accepted"])
        self.assertEqual(passed["historical_target_rate"], 0.15)
        self.assertEqual(passed["estimated_net_bps"], -5)
        self.assertFalse(experimental.estimate(*args, 88, 1)["accepted"])

    def test_archive_assumes_stop_first_if_one_minute_hits_both_levels(self):
        rows = [[START, 100, 104, 98, 103, 1]]
        _, reason, net = simulate(rows, 100, 99, 103, 1, 0.00055, 0.0001)
        self.assertEqual(reason, "SL")
        self.assertLess(net, -100)

    def test_experimental_profile_is_captured_for_failed_breakout_and_survives_restart(self):
        original = self.feed.strategy_snapshot

        def failed_breakout(symbol, window_size):
            snap = original(symbol, window_size)
            snap["strategy_bars"][-1].update(open=100.1, high=100.7, low=99.98, close=100.08, volume=20)
            return snap

        self.feed.strategy_snapshot = failed_breakout
        self.feed.bid, self.feed.ask = 100.06, 100.07
        engine = Engine(self.feed, self.path, PythonStrategy(), clock_ms=lambda: self.feed.now,
                        continuous=True, capital=CapitalSettings())
        self.addCleanup(engine.close)
        engine.set_experimental_protection(True)
        engine.start_session()
        engine.tick()
        signal = engine.list_signals(symbol=SYMBOLS[0])[0]
        opened = engine.confirm_entry(signal["id"])
        self.assertEqual(opened["protection_profile"], "combined_patient")
        self.assertGreaterEqual(opened["reward_risk"], 3)
        engine.close()

        engine = Engine(self.feed, self.path, PythonStrategy(), clock_ms=lambda: self.feed.now,
                        continuous=True, capital=CapitalSettings())
        self.addCleanup(engine.close)
        self.feed.now += 100
        engine.tick()
        self.feed.bid, self.feed.ask = 100.37, 100.38
        for offset in (59_900, 60_100, 119_900, 120_100):
            self.feed.now = START + offset
            engine.tick()
        settled = engine.list_trades()[0]
        self.assertEqual(settled["close_reason"], "SETUP_FAILED")
        self.assertEqual(settled["stop_loss"], opened["stop_loss"])
        self.assertEqual(settled["take_profit"], opened["take_profit"])
        self.assertIn("entry_invalidated", [item["code"] for item in settled["post_trade_review"]["review"]])

    def test_archive_context_never_selects_unfinished_example(self):
        book = ScenarioBook()
        row = book.examples[0]
        with self.subTest(card=row["id"]):
            self.feed.now = self.feed.candle_end = row["signal_at_ms"]
            snapshot = self.feed.strategy_snapshot(SYMBOLS[0], 13)
            strategy = PythonStrategy(book=book)
            setup, _ = strategy.classify(snapshot["strategy_bars"], self.feed.now)
            relevant = next(example for example in book.examples if example["symbol"] == SYMBOLS[0]
                            and example["scenario"] == "breakout" and example["action"] == "LONG")
            snapshot["snapshot_at_ms"] = relevant["outcome_at_ms"] - 1
            self.assertEqual(book.context(setup, snapshot)["example_ids"], [])
