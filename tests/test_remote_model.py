import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from terminal.engine import ProviderError, RiskSettings
from terminal.knowledge import Knowledge
from terminal.model_provider import CARDS
from terminal.model_tools import cases
from terminal.remote_model import API_KEY_ENV, RemoteModel


def answer(rules=()):
    return {"direction": "LONG", "probability_up": .5, "probability_down": .5, "expected_return_bps": 0,
            "reason": "Учебный ответ.", "rules": list(rules), "facts": [{"field": "price", "value": 10_000}]}


class RemoteModelTests(unittest.TestCase):
    def setUp(self):
        self.transport = RemoteModel("https://model.example/v1/", "test/model", "test-key")
        self.knowledge = Knowledge(CARDS)
        self.provider = self.transport.provider(risk=RiskSettings(), knowledge=self.knowledge)
        _, btc, eth, _ = cases()[0]
        self.snapshots = {"BTCUSDT": {**btc, "internal_account_detail": "local only"}, "ETHUSDT": eth}

    def test_https_request_includes_cards_and_validates_the_decision(self):
        def open_request(request, *, timeout):
            self.assertEqual(request.full_url, "https://model.example/v1/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
            self.assertGreater(timeout, 0)
            body = json.loads(request.data)
            self.assertEqual(body["model"], "test/model")
            self.assertEqual(body["max_completion_tokens"], 1800)
            self.assertNotIn("reasoning", body)
            self.assertIn("Верни JSON", body["messages"][0]["content"])
            self.assertIn("Брайера", body["messages"][0]["content"])
            context = json.loads(body["messages"][1]["content"])
            self.assertNotIn("internal_account_detail", context["market"]["BTCUSDT"])
            self.assertGreater(len(context["reference"]), 0)
            self.assertLessEqual(len(context["reference"]), 4)
            self.assertEqual(set(context["reference"][0]), {"id", "text"})
            self.assertIn("execution-costs", {card["id"] for card in context["reference"]})
            first_rule = context["reference"][0]["id"]
            schema = body["response_format"]["json_schema"]
            self.assertTrue(schema["strict"])
            fields = schema["schema"]["properties"]["BTCUSDT"]["properties"]
            self.assertEqual(fields["probability_up"]["type"], "number")
            self.assertNotIn("plan", fields)
            answers = {symbol: answer([first_rule]) for symbol in schema["schema"]["required"]}
            return io.BytesIO(json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps(answers)}}]}).encode())

        with patch.object(self.transport._opener, "open", side_effect=open_request):
            decision = self.provider.decide(self.snapshots)["BTCUSDT"]
        self.assertEqual(decision.probability_up, .5)
        self.assertEqual(decision.model_version, "api:model.example/test/model")
        self.assertEqual(decision.knowledge_version, self.knowledge.version)
        self.assertTrue(decision.evidence)

    def test_polza_gemini_reserves_room_for_its_final_json(self):
        transport = RemoteModel("https://polza.ai/api/v1", "google/gemini-3.8-flash", "test-key")
        provider = transport.provider(risk=RiskSettings(), knowledge=self.knowledge)

        def open_request(request, *, timeout):
            body = json.loads(request.data)
            self.assertEqual(body["max_tokens"], 4096)
            self.assertNotIn("max_completion_tokens", body)
            self.assertEqual(body["reasoning"], {"effort": "low", "exclude": True})
            self.assertTrue(body["response_format"]["json_schema"]["strict"])
            answers = {symbol: answer() for symbol in self.snapshots}
            response = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answers)}}]}
            return io.BytesIO(json.dumps(response).encode())

        with patch.object(transport._opener, "open", side_effect=open_request):
            self.assertEqual(provider.decide(self.snapshots)["BTCUSDT"].probability_up, .5)

    def test_timed_prompt_requests_one_horizon_with_costs_and_allows_wait(self):
        provider = self.transport.provider(risk=RiskSettings(), knowledge=self.knowledge,
                                           holding_minutes=20, entry_delay_seconds=60)

        def response(messages, schema):
            self.assertIn("через 20 минут от входа", messages[0]["content"])
            context = json.loads(messages[1]["content"])
            self.assertEqual(context["holding_minutes"], 20)
            self.assertEqual(context["entry_delay_seconds"], 60)
            self.assertGreater(context["market"]["BTCUSDT"]["round_trip_cost_bps"], 0)
            fields = schema["properties"]["BTCUSDT"]["properties"]
            self.assertEqual(fields["direction"]["enum"], ["LONG", "SHORT", "WAIT"])
            self.assertNotIn("expected_return_bps", fields)
            return {
                "BTCUSDT": {"direction": "WAIT", "reason": "Движение слабо.", "rules": [], "facts": []},
                "ETHUSDT": {"direction": "LONG", "reason": "Продолжение роста.", "rules": [],
                            "facts": [{"field": "price", "value": 900}]},
            }

        with patch.object(self.transport, "complete", side_effect=response):
            decisions = provider.decide(self.snapshots)
        self.assertEqual(decisions["BTCUSDT"].action, "WAIT")
        self.assertTrue(decisions["BTCUSDT"].facts_valid)
        self.assertFalse(decisions["ETHUSDT"].facts_valid)

    def test_direction_only_timed_prompt_rejects_wait_per_symbol(self):
        provider = self.transport.provider(risk=RiskSettings(), knowledge=self.knowledge,
                                           holding_minutes=10, entry_delay_seconds=60, require_direction=True)

        def response(messages, schema):
            self.assertIn("закрытия через 10 минут от входа", messages[0]["content"])
            self.assertNotIn("WAIT", messages[0]["content"])
            fields = schema["properties"]["BTCUSDT"]["properties"]
            self.assertEqual(fields["direction"]["enum"], ["LONG", "SHORT"])
            return {
                "BTCUSDT": {"direction": "WAIT", "reason": "Сигнал слабый.", "rules": [], "facts": []},
                "ETHUSDT": {"direction": "SHORT", "reason": "Слабый перевес вниз.", "rules": [],
                            "facts": [{"field": "price", "value": 10_000}]},
            }

        with patch.object(self.transport, "complete", side_effect=response):
            decisions = provider.decide(self.snapshots)
        self.assertIn("некорректный прогноз", decisions["BTCUSDT"].reason)
        self.assertEqual(decisions["ETHUSDT"].action, "SHORT")
        self.assertTrue(decisions["ETHUSDT"].facts_valid)

    def test_accepts_a_single_json_code_block_and_still_checks_fields(self):
        forecasts = {symbol: answer() for symbol in self.snapshots}
        block = "```json\n" + json.dumps(forecasts) + "\n```"

        def complete(content):
            response = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
            with patch.object(self.transport._opener, "open", return_value=io.BytesIO(json.dumps(response).encode())):
                return self.provider.decide(self.snapshots)

        self.assertEqual(complete(block)["BTCUSDT"].probability_up, .5)
        with self.assertRaisesRegex(ProviderError, "разобрать как JSON"):
            complete("Готово:\n" + block)
        del forecasts["BTCUSDT"]["probability_down"]
        checked = complete("```json\n" + json.dumps(forecasts) + "\n```")
        self.assertIsNone(checked["BTCUSDT"].probability_up)
        self.assertIn("Неверные поля", checked["BTCUSDT"].reason)
        self.assertEqual(checked["ETHUSDT"].probability_up, .5)

    def test_invalid_response_and_http_error_are_rejected(self):
        response = {"choices": [{"finish_reason": "length", "message": {"content": "invalid"}}]}
        with patch.object(self.transport._opener, "open", return_value=io.BytesIO(json.dumps(response).encode())):
            with self.assertRaisesRegex(ProviderError, "лимит токенов"):
                self.provider.decide(self.snapshots)
        err = HTTPError(self.transport.endpoint, 401, "test-key", {}, io.BytesIO(b"test-key"))
        with patch.object(self.transport._opener, "open", side_effect=err):
            with self.assertRaisesRegex(RuntimeError, r"^API не принял ключ\.$"):
                self.provider.decide(self.snapshots)

    def test_endpoint_and_key_validation(self):
        for bad in ("http://model.example/v1", "https://key@model.example/v1",
                    "https://model.example/v1?key=test-key"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                RemoteModel(bad, "test/model", "test-key")
        with patch.dict(os.environ, {API_KEY_ENV: ""}):
            with self.assertRaisesRegex(ValueError, API_KEY_ENV):
                RemoteModel("https://model.example/v1", "test/model")
        with patch.dict(os.environ, {API_KEY_ENV: "env-key"}):
            remote = RemoteModel("https://MODEL.EXAMPLE/chat/completions/", "test/model")
            self.assertEqual(remote.endpoint, "https://model.example/chat/completions")
