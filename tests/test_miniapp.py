from contextlib import closing
from hashlib import sha256
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import requests

from terminal.miniapp import MiniApplication, MiniServer, authenticated_user, bot_secret, mini_launch_url, ui_revision
from terminal.runtime import PROJECT, running_terminal
from terminal.telegram_bot import Bot
from terminal.telegram_terminal import ChatTerminal
from terminal.telegram_transport import BotState
from threading import Thread
from test_telegram_bot import FakeAPI, callback, message

TOKEN = "123456789:abcdefghijklmnopqrstuvwxyzedcf"


def signed(owner, *, date=None, extra=None):
    fields = {"auth_date": str(int(time.time() if date is None else date)),
              "user": json.dumps({"id": owner}), "query_id": "test",
              "signature": "third-party-signature", **(extra or {})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    return urlencode({**fields, "hash": hmac.new(bot_secret(TOKEN), check.encode(), sha256).hexdigest()})


class TelegramMiniTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        state = BotState(self.data / ".telegram.sqlite3")
        state.bind_bot(1111)
        state.consume_pair(state.issue_pair(), 42)
        self.addCleanup(state.close)
        self.state = state

    def test_signature_rejects_malformed_tampered_and_expired_identity(self):
        valid = signed(42)
        self.assertEqual(authenticated_user(valid, bot_secret(TOKEN)), 42)
        self.assertIsNone(authenticated_user(valid + "&user=%7B%22id%22%3A42%7D", bot_secret(TOKEN)))
        self.assertIsNone(authenticated_user(valid.replace("42", "43", 1), bot_secret(TOKEN)))
        self.assertIsNone(authenticated_user(signed(42, date=time.time() - 7300), bot_secret(TOKEN)))
        self.assertIsNone(authenticated_user(signed(42, extra={"chat_type": "group"}), bot_secret(TOKEN)))

    def test_layero_frontend_preflight_and_signed_requests(self):
        frontend = "https://terminal.example.com"
        origin = "https://terminal-api.example.com"
        public = {"Host": "terminal-api.example.com", "X-Forwarded-Proto": "https", "Origin": frontend}
        auth = {"Authorization": f"tma {signed(42)}"}
        preflight = {"Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "authorization,content-type"}
        with running_terminal(self.data) as (market, engine):
            app = MiniApplication(market, engine, PROJECT / "dist", "replay", self.data)
            with MiniServer(0, app, TOKEN, self.data, api_origin=origin, frontend_origin=frontend) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                url = f"http://127.0.0.1:{server.server_port}"
                try:
                    accepted = requests.options(url + "/api/sessions/start", timeout=3,
                                                headers={**public, **preflight})
                    self.assertEqual(accepted.status_code, 204)
                    self.assertEqual(accepted.headers["Access-Control-Allow-Origin"], frontend)
                    self.assertIn("Authorization", accepted.headers["Access-Control-Allow-Headers"])
                    other_site = {**public, "Origin": "https://other.layero.app"}
                    denied = requests.options(url + "/api/sessions/start", timeout=3,
                                              headers={**other_site, **preflight})
                    self.assertEqual(denied.status_code, 403)
                    self.assertNotIn("Access-Control-Allow-Origin", denied.headers)
                    self.assertEqual(requests.get(url + "/api/status", headers=public, timeout=3).status_code, 401)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3, headers={
                        **public, "Authorization": f"tma {signed(77)}"
                    }).status_code, 403)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3,
                                                  headers={**other_site, **auth}).status_code, 403)
                    status = requests.get(url + "/api/status", timeout=3, headers={**public, **auth})
                    self.assertEqual(status.status_code, 200)
                    self.assertEqual(status.headers["Access-Control-Allow-Origin"], frontend)
                    with patch("terminal.miniapp.LIVE_FRAMES", 1):
                        live = requests.get(url + "/api/mini/live", timeout=3, headers={**public, **auth})
                    self.assertEqual(live.status_code, 200)
                    self.assertEqual(live.headers["Access-Control-Allow-Origin"], frontend)
                    self.assertIn("data: ", live.text)
                    changed = requests.post(url + "/api/sessions/start", json={}, timeout=3,
                                            headers={**public, **auth})
                    self.assertEqual(changed.status_code, 200)
                    self.assertEqual(changed.headers["Access-Control-Allow-Origin"], frontend)
                finally:
                    server.shutdown()
                    worker.join()

    def test_mini_endpoints_and_real_paper_order_with_owner_auth(self):
        with running_terminal(self.data) as (market, engine):
            app = MiniApplication(market, engine, PROJECT / "dist", "replay", self.data)
            with MiniServer(0, app, TOKEN, self.data) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                url = f"http://127.0.0.1:{server.server_port}"
                authenticated = {"Authorization": f"tma {signed(42)}"}
                (self.data / ".mini").mkdir()
                (self.data / ".mini/origin").write_text("https://mini.example.test")
                public = {"Host": "mini.example.test", **authenticated}
                try:
                    page = requests.get(url, timeout=3)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.headers.get("Content-Encoding"), "gzip")
                    self.assertIn("data-mini", page.text)
                    self.assertIn("data-live-dashboard", page.text)
                    self.assertIn("telegram-web-app.js", page.text)
                    version = ui_revision(PROJECT / "dist")
                    self.assertIn(f'data-ui-version="{version}"', page.text)
                    self.assertIn(f'/mini.css?v={version}', page.text)
                    for asset in ("app.js", "chart.js", "mini-trading.js", "mini-boot.js"):
                        self.assertIn(f"/{asset}?v={version}", page.text)
                    self.assertEqual(page.headers["Cache-Control"], "no-store")
                    entry = requests.get(url + f"/app.js?v={version}", timeout=3)
                    self.assertIn(f'from "/chart.js?v={version}"', entry.text)
                    self.assertIn("immutable", entry.headers["Cache-Control"])
                    styles = requests.get(url + f"/mini.css?v={version}", timeout=3)
                    self.assertIn(".workspace {", styles.text)
                    self.assertIn(".mini-page", styles.text)
                    stale_version = "0"*16 if version != "0"*16 else "1"*16
                    stale_asset = requests.get(url + f"/app.js?v={stale_version}", timeout=3)
                    self.assertEqual((stale_asset.status_code, stale_asset.headers["Cache-Control"]), (410, "no-store"))
                    self.assertEqual(requests.get(url + "/api/status", timeout=3).status_code, 401)
                    self.assertEqual(requests.get(url + "/api/mini/dashboard?bootstrap=1", timeout=3).status_code, 401)
                    self.assertEqual(requests.get(url + "/api/mini/live", timeout=3).status_code, 401)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3,
                                                  headers={"Authorization": f"tma {signed(88)}"}).status_code, 403)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3,
                                                  headers={"Host": "other.test", **authenticated}).status_code, 403)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3, headers=public).status_code, 403)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3,
                                                  headers={**public, "X-Forwarded-Proto": "https, http"}).status_code, 403)
                    self.assertEqual(requests.get(url + "/api/status", timeout=3,
                                                  headers={**public, "X-Forwarded-Proto": "https"}).status_code, 200)
                    self.assertEqual(requests.post(url + "/api/settings/capital", timeout=3, json={},
                                                   headers={"Origin": "https://other.test", **authenticated}).status_code, 403)
                    self.assertEqual(requests.get(url + "/.telegram.sqlite3", timeout=3).status_code, 404)
                    deadline = time.monotonic() + 2
                    while not market.health()["fresh"] and time.monotonic() < deadline:
                        time.sleep(.05)
                    candles = requests.get(url + "/api/market/BTCUSDT/candles", headers=authenticated, timeout=3)
                    self.assertTrue(candles.json()["items"])
                    book = requests.get(url + "/api/market/BTCUSDT/book", headers=authenticated, timeout=3)
                    self.assertTrue(book.json()["bids"])
                    dashboard = requests.get(url + "/api/mini/dashboard?symbol=BTCUSDT&interval=5&accounting=1",
                                             headers=authenticated, timeout=3)
                    result = dashboard.json()
                    self.assertEqual(result["ui_version"], version)
                    self.assertNotIn("settings", result)
                    bootstrap = requests.get(url + "/api/mini/dashboard?bootstrap=1",
                                             headers=authenticated, timeout=3)
                    self.assertEqual(bootstrap.status_code, 200)
                    self.assertEqual(bootstrap.headers["Cache-Control"], "no-store")
                    self.assertEqual(bootstrap.json()["settings"]["symbols"], ["BTCUSDT", "ETHUSDT"])
                    self.assertTrue(bootstrap.json()["strategies"]["strategies"])
                    with patch("terminal.miniapp.LIVE_FRAMES", 3), patch("terminal.miniapp.LIVE_INTERVAL", .01):
                        with requests.get(url + "/api/mini/live?symbol=BTCUSDT&interval=5&accounting=1&bootstrap=1",
                                          headers=authenticated, timeout=3, stream=True) as live:
                            self.assertEqual(live.status_code, 200)
                            self.assertIn("text/event-stream", live.headers["Content-Type"])
                            self.assertIn("no-store", live.headers["Cache-Control"])
                            first, middle, last = (json.loads(line[6:]) for line in live.iter_lines()
                                                   if line.startswith(b"data: "))
                    self.assertTrue(first["accounting"]["book"]["fresh"])
                    self.assertIn("settings", first)
                    self.assertNotIn("candles", first)
                    self.assertNotIn("settings", middle)
                    self.assertNotIn("signals", middle)
                    self.assertGreaterEqual(len(middle["candles"]), 120)
                    self.assertTrue(last["partial_candles"])
                    self.assertLessEqual(len(last["candles"]), 2)
                    self.assertTrue(result["candles"])
                    self.assertTrue(result["snapshots"]["BTCUSDT"]["fresh"])
                    self.assertTrue(result["accounting"]["book"]["bids"])
                    last = result["candles"][-1]["time"]
                    delta = requests.get(url + f"/api/mini/dashboard?symbol=BTCUSDT&interval=5&after={last}",
                                         headers=authenticated, timeout=3).json()["candles"]
                    self.assertTrue(delta and all(bar["time"] >= last for bar in delta))
                    uncompressed = requests.get(url, headers={"Accept-Encoding": "gzip;q=0"}, timeout=3)
                    self.assertFalse(uncompressed.headers.get("Content-Encoding"))
                    order = requests.post(url + "/api/paper/orders", headers=authenticated, timeout=3,
                                          json={"symbol": "BTCUSDT", "action": "LONG", "kind": "MARKET", "notional": "100"})
                    self.assertEqual(order.json()["status"], "FILLED")
                    current = engine.list_trades()[0]
                    self.assertEqual(current["mode"], "paper")
                    result = requests.post(url + f"/api/trades/{current['id']}/close", headers=authenticated,
                                           json={}, timeout=3)
                    self.assertEqual(result.json()["status"], "CLOSED")
                    for symbol, side, multiple in (("BTCUSDT", "LONG", 3), ("ETHUSDT", "SHORT", 4)):
                        order = requests.post(url + "/api/paper/orders", headers=authenticated, timeout=3,
                                              json={"symbol": symbol, "action": side, "kind": "MARKET",
                                                    "notional": "100", "reward_multiple": multiple, "risk_percent": "0.35"})
                        filled = order.json()
                        self.assertEqual(filled["status"], "FILLED", filled)
                        trade = next(row for row in engine.list_trades() if row["id"] == filled["trade_id"])
                        entry, stop, target = (trade[key] for key in ("entry_price", "stop_loss", "take_profit"))
                        self.assertAlmostEqual(abs(entry - stop), entry * .0035, places=6)
                        self.assertAlmostEqual(abs(target - entry) / abs(entry - stop), multiple, places=6)
                        self.assertEqual(entry > stop, side == "LONG")
                        self.assertEqual(target > entry, side == "LONG")
                finally:
                    server.shutdown()
                    worker.join()

    def test_chat_changes_to_notifications_and_alerts_are_sent_once(self):
        (self.data / ".mini").mkdir()
        (self.data / ".mini/origin").write_text("https://mini.example.test")
        with running_terminal(self.data) as (market, engine):
            api = FakeAPI()
            terminal = ChatTerminal(engine, market, self.data)
            bot = Bot(api, self.state, terminal, clock=lambda: 1000, mini_directory=self.data)
            legacy = terminal.view_balance("125", "8").buttons[0][0][1]
            bot.callback(callback(42, legacy))
            self.assertEqual(engine.leverage, 10)
            self.assertEqual(api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"],
                             mini_launch_url("https://mini.example.test", PROJECT / "dist"))
            bot.message(message(42, "/balance 100 8"))
            self.assertEqual(engine.leverage, 10)
            deadline = time.monotonic() + 3
            while not market.health()["fresh"] and time.monotonic() < deadline:
                time.sleep(.02)
            order = engine.paper.place("ETHUSDT", "LONG", "MARKET", 25, 10)
            engine.close_trade(order["trade_id"])
            Bot(api, self.state, terminal, clock=lambda: time.time() + 31, mini_directory=self.data).notify()
            with closing(BotState(self.data / ".telegram.sqlite3")) as reopened:
                Bot(api, reopened, terminal, mini_directory=self.data).notify()
            sent = [entry for entry in api.calls if entry[0] == "sendMessage"]
            self.assertEqual(len(sent), 2)
            self.assertIn("закрыта", sent[-1][1]["body"]["text"])


if __name__ == "__main__":
    unittest.main()
