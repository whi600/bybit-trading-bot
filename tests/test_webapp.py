import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from terminal.bridge import LocalDecisionProvider
from terminal.engine import Engine, RecordNotFound
from terminal.market import MarketFeed
from terminal.webapp import TerminalApplication, TerminalHandler


class MemoryHandler(TerminalHandler):
    def setup(self):
        self.rfile, self.wfile = self.request

    def finish(self):
        pass


def wire_request(server, method, path, *, headers=(), payload=b""):
    head = "\r\n".join((f"{method} {path} HTTP/1.1", *headers, "", ""))
    source = io.BytesIO(head.encode("ascii") + payload)
    output = io.BytesIO()
    MemoryHandler((source, output), ("127.0.0.1", 42), server)
    response_head, data = output.getvalue().split(b"\r\n\r\n", 1)
    return int(response_head.split()[1]), response_head, data


class WireTests(unittest.TestCase):
    def setUp(self):
        assets = tempfile.TemporaryDirectory()
        self.addCleanup(assets.cleanup)
        root = Path(assets.name)
        (root / "index.html").write_text("<html>Терминал</html>", encoding="utf-8")
        self.engine = Mock()
        self.engine.status.return_value = {"status": "IDLE", "server_ts": 1000,
                                           "provider": {"name": "demo", "ready": True}}
        self.engine.settings.return_value = {"cycle_seconds": 120}
        self.market = Mock()
        self.market.health.return_value = {"source": "replay", "fresh": True, "status": "replay"}
        app = TerminalApplication(self.market, self.engine, root, "replay")
        self.server = SimpleNamespace(app=app, allowed_hosts={"127.0.0.1:8765", "localhost:8765"})

    def request(self, method, path, *, headers=(), payload=b""):
        return wire_request(self.server, method, path, headers=headers, payload=payload)

    def local_request(self, method, path, *, headers=(), payload=b""):
        return self.request(method, path, headers=("Host: 127.0.0.1:8765", *headers), payload=payload)

    def test_static_head_and_path_boundary(self):
        status, headers, data = self.local_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: text/html; charset=utf-8", headers)
        self.assertIn("Терминал".encode(), data)
        self.assertEqual(self.local_request("HEAD", "/")[2], b"")
        self.assertEqual(self.local_request("GET", "/%2e%2e/secret")[0], 404)

    def test_health_and_market_candles(self):
        status, _, data = self.local_request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.market.candles.return_value = [{"time": 1000, "confirmed": True}]
        status, _, data = self.local_request("GET", "/api/market/ETHUSDT/candles?interval=15&limit=4")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["items"], self.market.candles.return_value)
        self.market.candles.assert_called_once_with("ETHUSDT", "15", 4)
        self.assertEqual(self.local_request("GET", "/api/market/ETHUSDT/candles?interval=60")[0], 200)
        self.assertEqual(self.local_request("GET", "/api/market/ETHUSDT/candles?interval=120")[0], 400)
        self.assertEqual(self.local_request("GET", "/api/signals?limit=900")[0], 400)

    def test_mutation_checks_origin_and_body(self):
        self.engine.confirm_entry.return_value = {"id": "trade"}
        self.assertEqual(self.request("POST", "/api/sessions/start", headers=("Host: forged.example",))[0], 403)
        self.assertEqual(self.local_request("POST", "/api/sessions/start", headers=("Origin: https://remote.example",))[0], 403)
        self.engine.start_session.assert_not_called()
        body = b'{"price":"100.05"}'
        status, _, data = self.local_request("POST", "/api/signals/signal_1/confirm", payload=body,
            headers=("Origin: http://127.0.0.1:8765", "Content-Type: application/json", f"Content-Length: {len(body)}"))
        self.assertEqual((status, json.loads(data)), (200, {"id": "trade"}))
        self.engine.confirm_entry.assert_called_once_with("signal_1", price="100.05")
        self.assertEqual(self.local_request("POST", "/api/sessions/start", headers=("Content-Length: 99",))[0], 415)

    def test_session_targets_and_lookup(self):
        self.engine.stop_session.return_value = {"status": "STOPPED"}
        self.assertEqual(self.local_request("POST", "/api/sessions/s1/stop")[0], 200)
        self.engine.stop_session.assert_called_once_with("s1")
        self.engine.session_report.side_effect = RecordNotFound("Сессия не найдена")
        self.assertEqual(self.local_request("GET", "/api/sessions/unknown/report")[0], 404)


class LocalApplicationTests(unittest.TestCase):
    def test_offline_session_over_http_with_real_dashboard_assets_and_paper_trade(self):
        market = MarketFeed()
        market.start()
        self.addCleanup(market.stop)
        engine = Engine(market, ":memory:", synchronous_provider=True)
        self.addCleanup(engine.close)
        app = TerminalApplication(market, engine, Path(__file__).resolve().parent.parent / "dist", "replay")
        server = SimpleNamespace(app=app, allowed_hosts={"127.0.0.1:8765"})

        def request(method, path):
            return wire_request(server, method, path, headers=("Host: 127.0.0.1:8765",))

        def json_request(method, path):
            status, _, data = request(method, path)
            self.assertEqual(status, 200, data)
            return json.loads(data)

        until = time.monotonic() + 2
        while not market.health()["fresh"] and time.monotonic() < until:
            time.sleep(0.02)
        self.assertTrue(json_request("GET", "/api/health")["ok"])
        for asset in ("/", "/app.js", "/styles.css", "/chart.js"):
            self.assertEqual(request("GET", asset)[0], 200)
        data = b'{"balance_usdt":"50.00","leverage":10}'
        status, _, response = wire_request(server, "POST", "/api/settings/capital", payload=data, headers=(
            "Host: 127.0.0.1:8765", "Content-Type: application/json", f"Content-Length: {len(data)}"))
        self.assertEqual(status, 200, response)
        self.assertEqual(json.loads(response)["capital"]["leverage"], 10)
        self.assertEqual(json_request("GET", "/api/settings")["capital"]["balance_usdt"], 50)
        session = json_request("POST", "/api/sessions/start")
        engine.tick()
        signals = json_request("GET", "/api/signals")["items"]
        self.assertEqual({signal["symbol"] for signal in signals}, {"BTCUSDT", "ETHUSDT"})
        signal = next(item for item in signals if item["symbol"] == "BTCUSDT")
        self.assertEqual(signal["status"], "ACTIVE")
        confirmation = f"/api/signals/{signal['id']}/confirm"
        trade = json_request("POST", confirmation)
        self.assertEqual(trade["leverage"], 10)
        self.assertLess(trade["notional"], 500)
        self.assertIsNone(trade["deadline_at"])
        self.assertEqual(json_request("POST", confirmation)["id"], trade["id"])
        self.assertEqual(json_request("GET", "/api/trades?symbol=ETHUSDT")["items"], [])
        closed = json_request("POST", f"/api/trades/{trade['id']}/close")
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(json_request("POST", f"/api/sessions/{session['id']}/stop")["status"], "STOPPED")
        report = json_request("GET", f"/api/sessions/{session['id']}/report")
        self.assertEqual(report["stats"]["closed_trades"], 1)
        self.assertEqual(request("GET", "/api/signals/unknown")[0], 404)


class BridgeTests(unittest.TestCase):
    def test_pair_contract_and_local_only(self):
        for invalid in ("https://example.org/decide", "http://127.0.0.1/", "http://user@localhost/decide"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                LocalDecisionProvider(invalid)
        provider = LocalDecisionProvider("http://127.0.0.1:8090/decide")
        provider._opener = Mock()
        provider._opener.open.return_value = io.BytesIO(b'{"decisions":{"BTCUSDT":{"action":"WAIT"},"ETHUSDT":{"action":"WAIT"}}}')
        pair = {"BTCUSDT": {"price": 50}, "ETHUSDT": {"price": 20}}
        self.assertEqual(set(provider.decide(pair)), set(pair))
        request = provider._opener.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"snapshots": pair})
        provider._opener.open.return_value = io.BytesIO(b'{"decisions":{"BTCUSDT":{"action":"WAIT"}}}')
        with self.assertRaises(ValueError):
            provider.decide(pair)
