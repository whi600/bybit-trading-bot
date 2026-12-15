from pathlib import Path
from io import StringIO
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import requests

from terminal.hosting_renewal import BILLING_URL, DAY, PLAN_DURATION, HostingRenewal, parse_deadline
from terminal.runtime import running_terminal
from terminal.telegram_bot import Bot, main
from terminal.telegram_terminal import ChatTerminal, signal_reply, exit_reply
from terminal.telegram_transport import BotState, TelegramAPI, TelegramError


def message(account, text, *, kind="private", dated=1000):
    return {"date": dated, "from": {"id": account}, "chat": {"id": account, "type": kind}, "text": text}


def callback(account, data, *, kind="private"):
    return {"id": "test-callback", "from": {"id": account},
            "message": {"chat": {"id": account, "type": kind}}, "data": data}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.batch = []

    def call(self, method, **fields):
        self.calls.append((method, fields))

    def updates(self, offset):
        return self.batch


class TelegramTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.clock = 1000
        state = BotState(self.path / "bot.sqlite3", clock=lambda: self.clock)
        self.addCleanup(state.close)
        state.bind_bot(123456789)
        self.state = state

    def test_signal_copy_buttons_keep_exact_values_for_bybit(self):
        reply = signal_reply({
            "symbol": "DOGEUSDT", "action": "SHORT", "entry_kind": "POST_ONLY",
            "entry_low": 0.102345, "entry_high": 0.102345, "quantity": 120.5,
            "stop_loss": 0.103019, "take_profit": 0.100225, "leverage": 10,
            "margin_usdt": 1.23325725, "expires_at": 1_003_000, "reason": "Цена удержала уровень.",
            "cost_preview": {"loss_at_stop_usdt": .12, "net_at_target_usdt": .36},
        }, "https://example.test")
        self.assertIn("ШОРТ", reply.text)
        self.assertIn("Чистыми на цели", reply.text)
        keyboard = reply.markup()["inline_keyboard"]
        self.assertEqual([b["copy_text"]["text"] for row in keyboard[:2] for b in row],
                         ["0.102345", "120.5", "0.103019", "0.100225"])
        self.assertIn("DOGEUSDT", keyboard[2][0]["copy_text"]["text"])
        self.assertEqual(keyboard[3][0]["web_app"]["url"], "https://example.test")

    def test_timer_alert_includes_manual_and_sercrypto_bybit_positions(self):
        for origin in ({"order_id": "paper-order"}, {"execution_profile": "sercrypto"}):
            trade = {**origin, "symbol": "DOGEUSDT", "action": "SHORT", "source": "bybit",
                     "exit_quote_at": 999_000, "exit_price": .05, "pnl_net": -.12, "close_reason": "TIME"}
            self.assertIn("Закончилось время удержания", exit_reply(trade, 1000).text)
            trade.update(close_reason="NET_PROFIT_30M", pnl_net=.01)
            self.assertIn("30 минут", exit_reply(trade, 1000).text)
            trade.update(close_reason="NO_QUOTE", exit_price=None, pnl_net=None)
            self.assertIn("Результат неизвестен", exit_reply(trade, 1000).text)

    def test_exit_alert_distinguishes_fresh_instructions_from_journal_updates(self):
        self.state.consume_pair(self.state.issue_pair(), 42)
        api = FakeAPI()
        terminal = Mock()
        terminal.market.source = "bybit"
        terminal.engine.signal_alerts.return_value = []
        trade = {"id": "profit", "symbol": "XRPUSDT", "action": "SHORT", "execution_profile": "level-hold",
                 "close_reason": "NET_PROFIT_30M", "closed_at": 999_000, "exit_quote_at": 999_000,
                 "exit_price": .713568, "pnl_net": .127345, "fees": .047}
        old = {**trade, "id": "stale", "closed_at": 999_500, "exit_quote_at": 960_000}
        manual = {**trade, "id": "manual", "close_reason": "MANUAL"}
        events = [(1, trade), (2, old), (3, manual)]
        terminal.engine.closed_trade_events.side_effect = lambda cursor: [event for event in events if event[0] > cursor]
        bot = Bot(api, self.state, terminal, clock=lambda: self.clock, mini_directory=self.path,
                  deployed_url="https://mini.example.test")
        bot.notify()
        bot.notify()
        sent = [values["body"] for method, values in api.calls if method == "sendMessage"]
        self.assertEqual([body["chat_id"] for body in sent], [42, 42, 42])
        self.assertIn("Сигнал на выход · XRPUSDT · ШОРТ", sent[0]["text"])
        self.assertIn("закрой её вручную", sent[0]["text"])
        self.assertIn("0,713568 USDT", sent[0]["text"])
        self.assertIn("уведомление с задержкой", sent[1]["text"])
        self.assertNotIn("закрой её", sent[1]["text"])
        self.assertNotIn("Сигнал на выход", sent[2]["text"])
        self.assertEqual(self.state.closed_cursor("bybit"), 3)

    def test_pair_code_single_use_expires_and_does_not_bind_groups(self):
        with running_terminal(self.path / "paper") as (market, engine):
            api = FakeAPI()
            terminal = ChatTerminal(engine, market, self.path, clock=lambda: self.clock)
            bot = Bot(api, self.state, terminal, clock=lambda: self.clock)
            code = self.state.issue_pair()
            bot.message(message(42, f"/start {code}", kind="group"))
            self.assertIsNone(self.state.owner)
            bot.message(message(42, "/start"))
            self.assertEqual(api.calls, [])
            self.clock += 601
            bot.message(message(42, f"/start {code}", dated=self.clock))
            self.assertIsNone(self.state.owner)
            valid = self.state.issue_pair()
            bot.message(message(42, f"/start {valid}", dated=self.clock))
            self.assertEqual(self.state.owner, 42)
            self.assertFalse(self.state.consume_pair(valid, 88))
            bot.message(message(88, "/status", dated=self.clock))
            self.assertEqual(len(api.calls), 1)
            self.assertEqual(api.calls[0][1]["body"]["chat_id"], 42)
            self.assertEqual((self.path / "bot.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_authorized_buttons_change_simulator_once_and_confirm_cannot_repeat(self):
        self.state.consume_pair(self.state.issue_pair(), 42)
        with running_terminal(self.path / "paper") as (market, engine):
            api = FakeAPI()
            terminal = ChatTerminal(engine, market, self.path, clock=lambda: self.clock)
            bot = Bot(api, self.state, terminal, clock=lambda: self.clock)
            bot.message(message(42, "/balance 75 8"))
            payload = api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertEqual(engine.leverage, 10)
            bot.callback(callback(88, payload))
            self.assertEqual(engine.leverage, 10)
            bot.callback(callback(42, payload))
            self.assertEqual(engine.leverage, 8)
            bot.callback(callback(42, payload))
            self.assertIn("истекло", api.calls[-1][1]["body"]["text"])
            bot.message(message(42, "/session"))
            payload = api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            api.batch = [{"update_id": 101, "callback_query": callback(42, payload)}]
            bot.once()
            replies = len(api.calls)
            bot.once()
            self.assertEqual(len(api.calls), replies)
            self.assertEqual(engine.status()["session"]["status"], "RUNNING")
            self.assertEqual(self.state.offset, 102)

    def test_chart_and_manual_trade_use_existing_paper_engine(self):
        self.state.consume_pair(self.state.issue_pair(), 42)
        with running_terminal(self.path / "paper") as (market, engine):
            deadline = time.monotonic() + 3
            while not market.health()["fresh"] and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(market.health()["fresh"])
            api = FakeAPI()
            terminal = ChatTerminal(engine, market, self.path, clock=lambda: self.clock)
            bot = Bot(api, self.state, terminal, clock=lambda: self.clock)
            bot.message(message(42, "/chart BTC 5"))
            method, payload = api.calls[-1]
            self.assertEqual(method, "sendPhoto")
            self.assertTrue(payload["files"]["photo"][1].startswith(b"\x89PNG"))

            # Use market quotes directly in the existing simulator after the confirmation.
            bot.message(message(42, "/order BTC LONG MARKET 100"))
            confirm = api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertEqual(engine.list_trades(), [])
            bot.callback(callback(42, confirm))
            self.assertEqual(len(engine.list_trades()), 1)
            self.assertEqual(engine.list_trades()[0]["mode"], "paper")
            bot.message(message(42, "/positions"))
            close = api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            bot.callback(callback(42, close))
            self.assertEqual(engine.list_trades()[0]["status"], "CLOSED")
            bot.message(message(42, "/history"))
            self.assertIn("BTCUSDT", api.calls[-1][1]["body"]["text"])

    def test_network_error_does_not_expose_token(self):
        token = "123456789:abcdefghijklmnopqrstuvwxyz_abcdefg"
        api = TelegramAPI(token)
        self.addCleanup(api.close)
        with patch.object(api._http, "post", side_effect=requests.Timeout(api._url)):
            with self.assertRaises(TelegramError) as info:
                api.identity()
        self.assertNotIn(token, str(info.exception))

    def test_reply_is_retried_after_restart_without_replaying_update(self):
        self.state.consume_pair(self.state.issue_pair(), 42)
        api = FakeAPI()
        api.batch = [{"update_id": 55, "message": message(42, "/start")}]
        bot = Bot(api, self.state, None, clock=lambda: self.clock, mini_directory=self.path)
        with patch.object(api, "call", side_effect=TelegramError("Temporary failure", 429, 17)):
            with self.assertRaises(TelegramError) as error:
                bot.once()
        self.assertEqual(error.exception.retry_after, 17)
        self.assertEqual(self.state.offset, 56)
        self.assertEqual(len(self.state.queued_replies()), 1)
        reopened = BotState(self.path / "bot.sqlite3")
        self.addCleanup(reopened.close)
        Bot(api, reopened, None, clock=lambda: self.clock, mini_directory=self.path).once()
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(reopened.queued_replies(), [])

    def test_hosting_reminders_survive_restart_and_retry_failed_send(self):
        deadline = self.clock + PLAN_DURATION
        self.state.set_hosting_deadline(deadline)
        renewal = HostingRenewal(self.state, lambda: self.clock)
        sent = []

        def send(owner, reply):
            self.assertEqual(owner, 42)
            sent.append(reply.text)

        self.clock = deadline - DAY - 1
        renewal.notify(42, send)
        renewal.notify(42, send)
        self.assertEqual(len(sent), 1)
        self.assertIn("включены", sent[-1])

        for seconds, label in ((DAY, "суток"), (6 * 3600, "шести часов"), (3600, "часа")):
            self.clock = deadline - seconds
            with self.assertRaises(TelegramError):
                renewal.notify(42, Mock(side_effect=TelegramError("Test failure")))
            renewal.notify(42, send)
            reopened = BotState(self.path / "bot.sqlite3")
            try:
                HostingRenewal(reopened, lambda: self.clock).notify(42, send)
            finally:
                reopened.close()
            self.assertIn(f"меньше {label}", sent[-1])
        self.clock = deadline + 1
        renewal.notify(42, send)
        self.assertEqual(len(sent), 4)

    def test_hosting_renewal_buttons_are_owner_only_and_cannot_replay(self):
        self.state.consume_pair(self.state.issue_pair(), 42)
        self.clock = parse_deadline("05.12.2026 17:54")
        deadline = self.clock + DAY
        self.state.set_hosting_deadline(deadline)
        api = FakeAPI()
        bot = Bot(api, self.state, None, clock=lambda: self.clock, mini_directory=self.path)
        bot.message(message(42, "/renewal", dated=self.clock))
        keyboard = api.calls[-1][1]["body"]["reply_markup"]["inline_keyboard"]
        self.assertEqual(keyboard[0][0]["url"], BILLING_URL)
        payload = keyboard[1][0]["callback_data"]
        bot.callback(callback(88, payload))
        bot.callback(callback(42, payload, kind="group"))
        self.assertEqual(self.state.hosting_deadline, deadline)

        bot.callback(callback(42, payload))
        renewed_deadline = self.clock + PLAN_DURATION
        self.assertEqual(self.state.hosting_deadline, renewed_deadline)
        self.clock += 30
        bot.callback(callback(42, payload))
        self.assertEqual(self.state.hosting_deadline, renewed_deadline)
        self.assertIn("прошлого", api.calls[-1][1]["body"]["text"])

        bot.message(message(42, "/renewal 09.12.2026 16:00", dated=self.clock))
        self.assertEqual(self.state.hosting_deadline, parse_deadline("09.12.2026 16:00"))

    def test_systemd_can_retry_transient_telegram_startup(self):
        for error, code in ((TelegramError("Связь прервалась."), 1), (TelegramError("Неверный токен.", 401), 2)):
            with self.subTest(code=code):
                with (
                    patch("sys.argv", ["telegram_bot", "run"]),
                    patch("sys.stderr", StringIO()),
                    patch("terminal.telegram_bot.serve", side_effect=error),
                ):
                    self.assertEqual(main(), code)

    def test_systemd_retries_locked_keyring_but_stops_without_bot_token(self):
        outcomes = (({"side_effect": OSError("Хранилище ключей ещё недоступно.")}, 1),
                    ({"return_value": ""}, 2))
        for keyring, expected in outcomes:
            with self.subTest(expected=expected):
                with (patch("sys.argv", ["telegram_bot", "run"]),
                      patch("sys.stderr", StringIO()),
                      patch("terminal.telegram_bot.load_api_key", **keyring)):
                    self.assertEqual(main(), expected)


if __name__ == "__main__":
    unittest.main()
