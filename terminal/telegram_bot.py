"""Run the paper trading terminal and private Telegram notifications."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import fcntl
from getpass import getpass
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
from subprocess import DEVNULL, TimeoutExpired, run
import sys
from tempfile import NamedTemporaryFile
from threading import Event
from time import monotonic, time

from .hosting_renewal import DEADLINE_FILE, HostingRenewal, parse_deadline
from .runtime import DEFAULT_DATA, PROJECT, RuntimeInUse, running_terminal
from .secret_store import load_api_key, save_api_key
from .telegram_terminal import ChatTerminal, Reply, exit_reply, signal_reply
from .telegram_transport import API_ORIGIN, BotState, TelegramAPI, TelegramError
from .miniapp import MiniApplication, https_origin, mini_launch_url, mini_url, running_miniapp

STATE_FILE = ".telegram.sqlite3"
UNIT = "trading-assistant-telegram.service"


class TelegramCredentialUnavailable(OSError):
    """The saved bot token could not be read from the desktop keyring yet."""


def private_sender(message, sender):
    chat = message.get("chat") or {}
    account = (sender or {}).get("id")
    return (account if type(account) is int and account > 0 and chat.get("type") == "private"
            and chat.get("id") == account else None)


class Bot:
    def __init__(self, api, state, terminal, *, clock=time, mini_directory=None, deployed_url=""):
        self.api = api
        self.state = state
        self.terminal = terminal
        self.clock = clock
        self.mini_directory = mini_directory
        self.deployed_url = deployed_url
        self.renewal = HostingRenewal(state, clock) if mini_directory is not None else None
        self._handling_update = False

    def welcome(self):
        if self.mini_directory is None:
            return self.terminal.view_menu()
        return Reply("Торговый ассистент · сигналы и уведомления. Для графиков и сделок открой терминал.",
                     web_app=self.launch_url())

    def launch_url(self):
        return self.deployed_url or mini_launch_url(mini_url(self.mini_directory), PROJECT / "dist")

    def notify(self):
        owner = self.state.owner
        if owner is None or self.mini_directory is None:
            return
        engine = self.terminal.engine
        source = self.terminal.market.source
        for event_id, trade in engine.closed_trade_events(self.state.closed_cursor(source)):
            key = f"closed:{trade['id']}"
            if not self.state.delivered(key):
                self._reply(owner, exit_reply(trade, self.clock(), self.launch_url()))
                self.state.mark_delivered(key)
            self.state.advance_closed_cursor(source, event_id)
        for row in engine.signal_alerts():
            key = f"signal:{row['id']}"
            if self.state.delivered(key):
                continue
            self._reply(owner, signal_reply(row, self.launch_url()))
            self.state.mark_delivered(key)
        self.renewal.notify(owner, self._reply)

    def _reply(self, chat_id, reply):
        body = {"chat_id": chat_id}
        markup = reply.markup()
        if reply.photo:
            body["caption"] = reply.text[:1000]
            if markup:
                body["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        else:
            body["text"] = reply.text[:4000]
            if markup:
                body["reply_markup"] = markup
        if self._handling_update:
            self.state.queue_reply(body, reply.photo)
        else:
            self._send_reply(body, reply.photo)

    def _send_reply(self, body, photo):
        if photo:
            self.api.call("sendPhoto", body=body, files={"photo": ("chart.png", photo, "image/png")})
        else:
            self.api.call("sendMessage", body=body)

    def flush_replies(self):
        for key, body, photo in self.state.queued_replies():
            try:
                self._send_reply(body, photo)
            except TelegramError as exc:
                if exc.code is None or exc.code >= 500 or exc.code in (401, 409, 429):
                    raise
                print(f"Ответ Telegram отклонён ({exc.code}).", flush=True)
            self.state.remove_reply(key)

    def message(self, message):
        chat = private_sender(message, message.get("from"))
        text = message.get("text")
        at = message.get("date")
        if chat is None or not isinstance(text, str) or type(at) is not int or not -30 <= self.clock() - at <= 180:
            return
        words = text.split()[:10]
        if not words or not words[0].startswith("/"):
            return
        action, *args = words
        command = action[1:].partition("@")[0].lower()
        owner = self.state.owner
        if owner is None:
            if command in ("start", "link") and len(args) == 1 and self.state.consume_pair(args[0], chat):
                self._reply(chat, self.welcome())
            return
        if chat == owner:
            if self.mini_directory is not None:
                if command == "renewal" and self.renewal.enabled:
                    self._reply(chat, self.renewal.command(args))
                elif command in ("start", "menu", "terminal"):
                    self._reply(chat, self.welcome())
            else:
                self._reply(chat, self.terminal.handle("menu" if command == "start" else command, args))

    def callback(self, callback):
        chat = private_sender(callback.get("message") or {}, callback.get("from"))
        if chat is None or chat != self.state.owner:
            return
        token = callback.get("data")
        query_id = callback.get("id")
        if not isinstance(token, str) or not isinstance(query_id, str):
            return
        try:
            self.api.call("answerCallbackQuery", body={"callback_query_id": query_id})
        except TelegramError:
            pass
        if self.mini_directory is not None:
            if token.startswith("renewal:"):
                if self.renewal.enabled:
                    self._reply(chat, self.renewal.confirm(token.removeprefix("renewal:")))
            else:
                self._reply(chat, self.welcome())
            return
        route, _, payload = token.partition(":")
        if route == "c":
            reply = self.terminal.confirm(payload)
        elif route == "v":
            command, *args = payload.split(":")
            reply = self.terminal.handle(command, args)
        else:
            return
        self._reply(chat, reply)

    def once(self, stop=None, *, updates=None, deliver=True):
        if updates is None:
            updates = self.api.updates(self.state.offset)
        updates = [u for u in updates if isinstance(u, dict) and type(u.get("update_id")) is int]
        for item in sorted(updates, key=lambda row: row["update_id"]):
            if stop and stop.is_set():
                break
            if item["update_id"] < self.state.offset:
                continue
            # A stale confirmation must never execute twice after a crash or restart.
            self.state.advance(item["update_id"] + 1)
            self._handling_update = True
            try:
                if isinstance(item.get("callback_query"), dict):
                    self.callback(item["callback_query"])
                elif isinstance(item.get("message"), dict) and str(item["message"].get("text", "")).strip():
                    self.message(item["message"])
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, TelegramError) as exc:
                print(f"Событие Telegram пропущено ({type(exc).__name__}).", flush=True)
            finally:
                self._handling_update = False
        if deliver and not (stop and stop.is_set()):
            self.flush_replies()


def run_bot(bot, quit_event, qt):
    poll = None
    poll_at = notify_at = 0
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-poll") as worker:
        while not quit_event.is_set():
            if qt is not None:
                qt.processEvents()
            if poll is not None and poll.done():
                completed, poll = poll, None
                try:
                    bot.once(quit_event, updates=completed.result(), deliver=False)
                except TelegramError as exc:
                    print(str(exc), flush=True)
                    if exc.code in (401, 409):
                        return 2
                    poll_at = monotonic() + (exc.retry_after or 3)
            if poll is None and monotonic() >= poll_at:
                poll = worker.submit(bot.api.updates, bot.state.offset)
            if monotonic() >= notify_at and not quit_event.is_set():
                try:
                    bot.flush_replies()
                    bot.notify()
                except TelegramError as exc:
                    print(str(exc), flush=True)
                    if exc.code in (401, 409):
                        return 2
                    notify_at = monotonic() + (exc.retry_after or 3)
                else:
                    notify_at = monotonic() + 1
            quit_event.wait(.2)
    return 0


def open_api(token):
    api = TelegramAPI(token)
    try:
        identity = api.identity()
        webhook = api.call("getWebhookInfo")
        if not isinstance(webhook, dict):
            raise TelegramError("Telegram вернул некорректный ответ о вебхуке.")
        if webhook.get("url"):
            raise TelegramError("У бота настроен вебхук. Для локального терминала нужен бот без него.", 409)
        return api, identity
    except Exception:
        api.close()
        raise


def bot_token(*, headless=False):
    if headless:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Задай TELEGRAM_BOT_TOKEN в настройках сервера.")
        return token
    try:
        token = load_api_key(API_ORIGIN)
    except OSError as exc:
        raise TelegramCredentialUnavailable(str(exc)) from None
    if not token:
        raise ValueError("Сначала запусти настройку Telegram-бота.")
    return token


def deployment_origins():
    api = https_origin(os.environ.get("TRADING_API_ORIGIN", ""))
    frontend = os.environ.get("TRADING_WEB_ORIGIN", "").strip()
    return api, https_origin(frontend) if frontend else ""


def serve(directory, mode, mini_port=None, *, headless=False, mini_bind="127.0.0.1", on_demand_depth=False):
    token = bot_token(headless=headless)
    if headless:
        api_origin, frontend_origin = deployment_origins()
        qt, socket_factory = None, None
    else:
        from PySide6.QtCore import QCoreApplication
        from .desktop_socket import DesktopSocket

        qt = QCoreApplication([])
        socket_factory = DesktopSocket if mode == "bybit" else None
        api_origin, frontend_origin = "", ""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    quit_event = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: quit_event.set())
    with (directory / ".telegram-bot.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeInUse("Локальный Telegram-бот уже работает.") from None
        api, identity = open_api(token)
        state = BotState(directory / STATE_FILE)
        try:
            state.bind_bot(identity["id"])
            if headless and mini_port and state.hosting_deadline is None:
                try:
                    deadline = parse_deadline((directory / DEADLINE_FILE).read_text(encoding="utf-8").strip())
                    state.set_hosting_deadline(deadline)
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    print(f"Проверь дату продления в {DEADLINE_FILE}.", flush=True)
            with running_terminal(directory, mode=mode, socket_factory=socket_factory,
                                  record_quotes=True, on_demand_depth=on_demand_depth) as (market, engine):
                print(f"@{identity['username']} готов · источник {mode} · виртуальные сделки.", flush=True)
                bot = Bot(api, state, ChatTerminal(engine, market, directory),
                          mini_directory=directory if mini_port else None, deployed_url=frontend_origin or api_origin)
                server = (running_miniapp(mini_port, MiniApplication(market, engine, PROJECT / "dist", mode, directory),
                                          token, directory, bind=mini_bind, api_origin=api_origin,
                                          frontend_origin=frontend_origin) if mini_port else nullcontext())
                with server:
                    if mini_port:
                        print(f"Telegram Mini App слушает {mini_bind}:{mini_port}.", flush=True)
                    return run_bot(bot, quit_event, qt)
        finally:
            state.close()
            api.close()
    return 0


def systemd_word(value):
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def install_service(directory, mode, mini_port=None):
    unit_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    unit_home.mkdir(parents=True, exist_ok=True)
    inhibit = shutil.which("systemd-inhibit")
    command = [sys.executable, "-u", "-m", "terminal.telegram_bot", "run", "--data-dir", str(directory),
               "--mode", mode]
    if mini_port:
        command += ["--mini-port", str(mini_port)]
    if inhibit:
        command = [inhibit, "--what=sleep", "--mode=block", "--who=Trading assistant",
                   "--why=Telegram trading terminal", *command]
    exec_line = " ".join(systemd_word(word).replace("$", "$$") for word in command)
    payload = ("[Unit]\nDescription=Торговый ассистент в Telegram\n"
               "\n[Service]\nType=simple\n"
               f"WorkingDirectory={str(PROJECT).replace('%', '%%')}\nExecStart={exec_line}\n"
               "Restart=on-failure\nRestartSec=10s\nRestartPreventExitStatus=2\n"
               "\n[Install]\nWantedBy=default.target\n")
    with NamedTemporaryFile("w", encoding="utf-8", dir=unit_home, delete=False) as stream:
        stream.write(payload)
        temporary = Path(stream.name)
    temporary.chmod(0o644)
    temporary.replace(unit_home / UNIT)
    for args in (["daemon-reload"], ["enable", "--now", UNIT]):
        result = run(["systemctl", "--user", *args], capture_output=True)
        if result.returncode:
            raise OSError("Не удалось запустить пользовательскую службу Telegram.")


def show_link(identity, code, dialog):
    username = identity["username"]
    if not code:
        text = f"Бот @{username} уже связан с личным чатом."
        if dialog:
            run(["kdialog", "--title", "Торговый ассистент", "--msgbox", text], check=False)
        else:
            print(text)
        return
    url = f"https://t.me/{username}?start={code}"
    if dialog:
        if shutil.which("xdg-open"):
            try:
                run(["xdg-open", f"tg://resolve?domain={username}&start={code}"],
                    stdout=DEVNULL, stderr=DEVNULL, check=False, timeout=8)
            except TimeoutExpired:
                pass
        run(["kdialog", "--title", "Торговый ассистент", "--msgbox",
             f"Открой чат @{username} и нажми «Запустить». Ссылка для привязки действует 10 минут.\n\n{url}"],
            check=False)
    else:
        print(f"Открой эту ссылку и нажми «Запустить». Ссылка действует 10 минут.\n{url}")


def setup(directory, mode, dialog):
    if dialog:
        result = run(["kdialog", "--title", "Терминал в Telegram", "--password",
                      "Вставь токен бота, полученный от @BotFather."], capture_output=True, text=True)
        if result.returncode:
            return 0
        token = result.stdout.strip()
    else:
        token = getpass("Токен от @BotFather: ").strip()
    api, identity = open_api(token)
    api.close()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = BotState(directory / STATE_FILE)
    try:
        state.bind_bot(identity["id"])
        save_api_key(API_ORIGIN, token)
        install_service(directory, mode)
        code = state.issue_pair()
    finally:
        state.close()
    show_link(identity, code, dialog)
    return 0


def pair(directory, dialog, *, headless=False):
    token = bot_token(headless=headless)
    api, identity = open_api(token)
    api.close()
    state = BotState(directory / STATE_FILE)
    try:
        state.bind_bot(identity["id"])
        code = state.issue_pair()
    finally:
        state.close()
    show_link(identity, code, dialog)
    return 0


def update_deployed_menu(directory):
    api_origin, frontend_origin = deployment_origins()
    api, identity = open_api(bot_token(headless=True))
    try:
        with sqlite3.connect((directory / STATE_FILE).resolve().as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute("SELECT owner FROM identity WHERE id=1 AND bot=?", (identity["id"],)).fetchone()
        if not row or not row[0]:
            raise ValueError("Сначала привяжи личный чат к этому боту.")
        button = {"type": "web_app", "text": "Терминал", "web_app": {"url": f"{frontend_origin or api_origin}/"}}
        api.call("setChatMenuButton", body={"chat_id": row[0], "menu_button": button})
        if api.call("getChatMenuButton", body={"chat_id": row[0]}) != button:
            raise ValueError("Telegram не подтвердил адрес кнопки «Терминал».")
        print("Кнопка «Терминал» обновлена.")
    finally:
        api.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Торговый терминал в Telegram.")
    modes = parser.add_subparsers(dest="command", required=True)
    for name in ("setup", "run", "pair", "menu"):
        command = modes.add_parser(name)
        command.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
        if name in ("setup", "run"):
            command.add_argument("--mode", choices=("bybit", "replay"), default="bybit")
        if name == "run":
            command.add_argument("--mini-port", type=int)
            command.add_argument("--mini-bind", default="127.0.0.1", choices=("127.0.0.1", "0.0.0.0"))
        if name in ("run", "pair"):
            command.add_argument("--headless", action="store_true")
        if name in ("setup", "pair"):
            command.add_argument("--dialog", action="store_true")
    args = parser.parse_args()
    try:
        directory = args.data_dir.resolve()
        if args.command == "setup":
            return setup(directory, args.mode, args.dialog)
        if args.command == "pair":
            return pair(directory, args.dialog, headless=args.headless)
        if args.command == "menu":
            return update_deployed_menu(directory)
        return serve(directory, args.mode, args.mini_port, headless=args.headless, mini_bind=args.mini_bind)
    except (ImportError, OSError, sqlite3.Error, TelegramError, RuntimeInUse, ValueError) as exc:
        message = str(exc)
        if getattr(args, "dialog", False):
            run(["kdialog", "--title", "Торговый ассистент", "--error", message], check=False)
        else:
            print(message, file=sys.stderr)
        if args.command == "run":
            if isinstance(exc, TelegramCredentialUnavailable):
                return 1
            if isinstance(exc, TelegramError) and exc.code not in (401, 403, 409):
                return 1
        return 2


if __name__ == "__main__":
    sys.exit(main())
