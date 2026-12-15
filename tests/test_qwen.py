import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from terminal.engine import RiskSettings, SYMBOLS
from terminal.knowledge import Knowledge
from terminal.model_tools import _example, benchmark
from terminal.model_provider import CARDS, PROMPT_VERSION
from terminal.qwen import LlamaServer, QwenProvider
from terminal.qwen_assets import Asset, download


class FixtureRunner:
    def __init__(self):
        self.calls = []

    def warm(self):
        pass

    def complete(self, messages, schema):
        context = json.loads(messages[1]["content"])
        self.calls.append(context)
        answers = {}
        for symbol in schema["required"]:
            up = .65 if symbol == "BTCUSDT" else .35
            answers[symbol] = {"direction": "LONG" if up > .5 else "SHORT",
                               "probability_up": up, "probability_down": 1 - up,
                               "expected_return_bps": 18 if up > .5 else -18, "reason": "Проверка правила.",
                               "rules": context["reference_by_symbol"][symbol][:1],
                               "facts": [{"field": "price", "value": context["market"][symbol]["price"]}]}
        return answers


class QwenTests(unittest.TestCase):
    def test_completion_uses_nested_json_schema_envelope(self):
        runner = object.__new__(LlamaServer)
        runner.weights = Path("model.gguf")
        schema = {"type": "object"}
        response = {"choices": [{"finish_reason": "stop", "message": {"content": '{"result":"READY"}'}}]}
        with patch.object(runner, "warm"), patch.object(runner, "_request", return_value=response) as request:
            self.assertEqual(runner.complete([], schema), {"result": "READY"})
        self.assertEqual(request.call_args.args[2]["response_format"],
                         {"type": "json_schema",
                          "json_schema": {"name": "MarketDecisions", "strict": True, "schema": schema}})

    def test_retrieval_is_bounded_and_paired_decisions_have_provenance(self):
        runner = FixtureRunner()
        knowledge = Knowledge(CARDS)
        provider = QwenProvider(runner, risk=RiskSettings(), knowledge=knowledge)
        pair = dict(zip(SYMBOLS, (_example(.25, 1), _example(-.15, -1)), strict=True))
        pair["BTCUSDT"]["future_price"] = 13_000
        result = provider.decide(pair)
        self.assertEqual([result[symbol].probability_up for symbol in SYMBOLS], [.65, .35])
        self.assertIsNone(result["BTCUSDT"].take_profit)
        self.assertEqual(result["BTCUSDT"].action, "LONG")
        self.assertTrue(result["BTCUSDT"].facts_valid)
        self.assertEqual(len(runner.calls), 1)
        self.assertLessEqual(len(runner.calls[0]["reference"]), 2)
        self.assertNotIn("future_price", runner.calls[0]["market"]["BTCUSDT"])
        self.assertTrue(result["BTCUSDT"].evidence)
        self.assertEqual(result["ETHUSDT"].knowledge_version, knowledge.version)
        self.assertEqual(result["BTCUSDT"].prompt_version, PROMPT_VERSION)
        provider.decide({**pair, "BTCUSDT": _example(.2, 1, spread=7.5, atr=8)})
        self.assertIn("volatility-atr", {card["id"] for card in runner.calls[-1]["reference"]})

    def test_model_can_forecast_against_ema_and_must_give_valid_probabilities(self):
        runner = FixtureRunner()
        provider = QwenProvider(runner, risk=RiskSettings(), knowledge=None)
        pair = {"BTCUSDT": _example(.25, 1), "ETHUSDT": _example(.2, 1)}
        pair["ETHUSDT"]["previous_signal"] = {"action": "WAIT", "age_s": 120, "valid_for_s": 0, "id": "local"}
        result = provider.decide(pair)
        self.assertLess(result["ETHUSDT"].probability_up, .5)
        self.assertIsNone(result["ETHUSDT"].take_profit)
        context = runner.calls[0]
        self.assertEqual(context["forecast_horizon_s"], 1800)
        self.assertEqual(context["market"]["ETHUSDT"]["previous_signal"],
                         {"action": "WAIT", "age_s": 120, "valid_for_s": 0})
        self.assertNotIn("allowed_action", context["market"]["ETHUSDT"])
        with patch.object(runner, "complete", return_value={
            symbol: {"direction": "LONG", "probability_up": .7, "probability_down": .5, "expected_return_bps": 18,
                     "reason": "Движение.", "rules": [], "facts": [{"field": "price", "value": 10_000}]}
            for symbol in SYMBOLS
        }):
            with self.assertRaisesRegex(ValueError, "в сумме"):
                provider.decide(pair)
        complete = runner.complete

        def partially_invalid(messages, schema):
            answers = complete(messages, schema)
            answers["ETHUSDT"]["probability_down"] = .9
            return answers

        with patch.object(runner, "complete", side_effect=partially_invalid):
            result = provider.decide(pair)
            self.assertEqual(result["BTCUSDT"].probability_up, .65)
            self.assertIsNone(result["ETHUSDT"].probability_up)
            self.assertIn("в сумме", result["ETHUSDT"].reason)

        def wrong_fact(messages, schema):
            answers = complete(messages, schema)
            answers["BTCUSDT"]["facts"][0]["value"] = 11_000
            return answers

        with patch.object(runner, "complete", side_effect=wrong_fact):
            result = provider.decide(pair)
            self.assertEqual(result["BTCUSDT"].action, "LONG")
            self.assertFalse(result["BTCUSDT"].facts_valid)
            self.assertEqual(result["BTCUSDT"].verified_facts, ())
            self.assertTrue(result["ETHUSDT"].facts_valid)

    def test_live_context_selects_research_cards_matching_available_market_fields(self):
        runner = FixtureRunner()
        knowledge = Knowledge(CARDS)
        provider = QwenProvider(runner, risk=RiskSettings(), knowledge=knowledge)
        pair = {"BTCUSDT": _example(.25, 1, imbalance=.6), "ETHUSDT": _example(-.2, -1)}
        pair["BTCUSDT"]["indicators"].update(taker_buy_ratio=.7, taker_window_trades=34)
        provider.decide(pair)
        card_ids = {card["id"] for card in runner.calls[-1]["reference"]}
        self.assertLessEqual(len(card_ids), 2)
        self.assertIn("execution-costs", card_ids)
        self.assertIn("book-depth", card_ids)
        pair["BTCUSDT"]["indicators"]["book_imbalance"] = .1
        provider.decide(pair)
        self.assertIn("trade-aggressor", runner.calls[-1]["reference_by_symbol"]["BTCUSDT"])
        self.assertNotIn("trade-aggressor", runner.calls[-1]["reference_by_symbol"]["ETHUSDT"])
        self.assertNotIn("liquidation-side", card_ids)
        research = knowledge.retrieve({"validation": 3, "trade-archive": 3})
        self.assertEqual({card["id"] for card in research}, {"chronological-validation", "archive-trades"})

        complete = runner.complete

        def cite_other_symbol(messages, schema):
            answers = complete(messages, schema)
            self.assertNotIn("trade-aggressor", schema["properties"]["ETHUSDT"]["properties"]["rules"]["items"]["enum"])
            answers["ETHUSDT"]["rules"] = ["trade-aggressor"]
            return answers

        with patch.object(runner, "complete", side_effect=cite_other_symbol):
            result = provider.decide(pair)
            self.assertFalse(result["ETHUSDT"].evidence_valid)
            self.assertEqual(result["ETHUSDT"].evidence, ())
            self.assertTrue(result["BTCUSDT"].evidence_valid)

    def test_stale_pair_skips_model_and_bad_schema_never_returns_a_signal(self):
        runner = FixtureRunner()
        provider = QwenProvider(runner, risk=RiskSettings(), knowledge=Knowledge(CARDS))
        both_stale = {symbol: _example(.24, 1, fresh=False) for symbol in SYMBOLS}
        self.assertEqual({row.action for row in provider.decide(both_stale).values()}, {"WAIT"})
        self.assertEqual(runner.calls, [])
        pair = dict(zip(SYMBOLS, (_example(.25, 1), _example(.22, 1, spread=20)), strict=True))
        decisions = provider.decide(pair)
        self.assertIsNotNone(decisions["ETHUSDT"].probability_up)
        with patch.object(runner, "complete", return_value={symbol: {"action": "LONG", "reason": "Сигнал", "rules": []}
                                                           for symbol in SYMBOLS}):
            with self.assertRaisesRegex(ValueError, "Неверные поля прогноза"):
                provider.decide(pair)

    def test_benchmark_compares_knowledge_on_identical_cases(self):
        runner = FixtureRunner()
        report = benchmark(runner, progress=lambda message: None)
        with_cards = report["variants"]["with_knowledge"]
        without_cards = report["variants"]["without_knowledge"]
        self.assertEqual([row["expected"] for row in with_cards["rows"]], [row["expected"] for row in without_cards["rows"]])
        self.assertEqual(sum(bool(call["reference"]) for call in runner.calls), report["paired_scenarios"])
        self.assertTrue(report["scenarios_are_synthetic"])


class AssetTests(unittest.TestCase):
    def test_resume_preserves_prefix_and_verifies_download(self):
        payload = b"hash-checked-file"
        spec = Asset("asset.bin", "https://example.org/asset.bin", len(payload), hashlib.sha256(payload).hexdigest())
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "asset.bin.part").write_bytes(payload[:5])

            def opened(request, timeout):
                self.assertEqual(request.get_header("Range"), "bytes=5-")
                result = io.BytesIO(payload[5:])
                result.status = 206
                result.headers = {"Content-Range": f"bytes 5-{len(payload)-1}/{len(payload)}"}
                return result

            with patch("terminal.qwen_assets.urlopen", opened):
                path = download(spec, root, progress=lambda message: None)
            self.assertEqual(path.read_bytes(), payload)
            self.assertFalse((root / "asset.bin.part").exists())
