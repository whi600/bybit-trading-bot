"""Private Telegram Mini App facade around the local paper terminal."""

from contextlib import closing, contextmanager
from gzip import compress
from hashlib import sha256
import hmac
from http import HTTPStatus
import json
from pathlib import Path
import re
import sqlite3
from threading import Thread
from time import sleep, time
from urllib.parse import parse_qs, parse_qsl, urlsplit

from .market import INTERVALS, SYMBOLS
from .telegram_terminal import ChatTerminal
from .webapp import ApiError, LOGGER, TerminalApplication, TerminalHandler, TerminalServer, _limit, _value, ROUTE_ID

AUTH_MAX_AGE = 2 * 60 * 60
MINI_PORT = 8766
MINI_FILES = ("index.html", "styles.css", "mini.css", "mini-boot.js", "app.js", "chart.js", "mini-trading.js")
LIVE_INTERVAL = 2
LIVE_FRAMES = 30
LIVE_TRADE_FIELDS = frozenset(("id", "status", "symbol", "action", "opened_at", "closed_at", "session_id",
                               "entry_price", "stop_loss", "take_profit", "margin", "fees", "close_reason", "pnl_net",
                               "pending_market_exit"))
LIVE_SIGNAL_DETAILS = frozenset(("snapshot", "knowledge_context", "evidence", "verified_facts", "risk_flags"))


def authenticated_user(raw, key, *, now=None):
    if len(raw) > 8192:
        return None
    try:
        fields = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=24, errors="strict")
        data = dict(fields)
        if len(data) != len(fields) or any(
            not re.fullmatch(r"[a-z_]{1,64}", name) or "\n" in value or "\r" in value for name, value in fields
        ):
            return None
        signature = data.pop("hash", "")
        if not re.fullmatch(r"[0-9a-f]{64}", signature):
            return None
        check = "\n".join(f"{name}={value}" for name, value in sorted(data.items()))
        expected = hmac.new(key, check.encode(), sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        date = int(data["auth_date"])
        clock = time() if now is None else now
        if not -30 <= clock - date <= AUTH_MAX_AGE:
            return None
        user = json.loads(data["user"])
        account = user.get("id") if isinstance(user, dict) else None
        return account if type(account) is int and account > 0 and data.get("chat_type", "private") in (
            "private", "sender",
        ) else None
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def bot_secret(token):
    return hmac.new(b"WebAppData", token.encode(), sha256).digest()


def https_origin(value):
    value = value.strip().rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value, re.ASCII):
        raise ValueError("Укажи HTTPS-адрес без пути, например https://terminal.example.com")
    return value


def mini_url(directory):
    try:
        return https_origin((Path(directory) / ".mini" / "origin").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""


def ui_revision(assets):
    revision = sha256()
    for name in MINI_FILES:
        stat = (assets / name).stat()
        revision.update(f"{name}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    return revision.hexdigest()[:16]


def mini_launch_url(origin, assets):
    return f"{origin}/?v={ui_revision(assets)}" if origin else ""


class MiniApplication(TerminalApplication):
    def __init__(self, market, engine, assets, mode, directory):
        super().__init__(market, engine, assets, mode)
        self.directory = directory

    def get(self, path, query):
        if path == "/api/mini/dashboard":
            return self.dashboard(query)
        if path == "/api/paper/orders":
            return {"items": self.engine.paper.orders(_limit(query, 30, 100))}
        if path == "/api/paper/wallet":
            return self.engine.paper.wallet()
        if path == "/api/test-reports":
            return {"text": ChatTerminal(self.engine, self.market, self.directory).view_tests().text}
        book = re.fullmatch(r"/api/market/([^/]+)/book", path)
        if book:
            return self.market.order_book(self.market_symbol(book[1]), _limit(query, 8, 20))
        return super().get(path, query)

    def dashboard(self, query, *, include_candles=True):
        symbol = _value(query, "symbol")
        interval = _value(query, "interval")
        accounting = _value(query, "accounting") == "1"
        requested_chart = symbol or interval or accounting
        names = (*SYMBOLS, self.market_symbol(symbol)) if requested_chart else SYMBOLS
        status = self.engine.status()
        trades = self.engine.list_trades(limit=100 if accounting else 30)
        recent_trade_ids = {row["id"] for row in trades}
        trades.extend(row for row in self.engine.open_trades() if row["id"] not in recent_trade_ids)
        signals = self.engine.list_signals(limit=30)
        compact = _value(query, "compact") == "1"
        if compact:
            signals = [{key: value for key, value in row.items() if key not in LIVE_SIGNAL_DETAILS}
                       for index, row in enumerate(signals) if index < 4 or row["status"] == "ACTIVE"]
            trades = [{key: value for key, value in row.items() if key in LIVE_TRADE_FIELDS}
                      for index, row in enumerate(trades) if index < 12 or row["status"] == "OPEN"]
        watching = (row["symbol"] for row in trades if row["status"] == "OPEN" and row["symbol"] in self.symbols)
        result = {
            "status": status, "health": self.health(status),
            "ui_version": ui_revision(self.assets),
            "snapshots": {name: self.market.snapshot(name) for name in dict.fromkeys((*names, *watching))},
            "signals": signals,
            "trades": trades,
        }
        if _value(query, "bootstrap") == "1":
            result.update(settings=self.settings(), strategies=self.engine.strategies())
        if requested_chart:
            if interval not in INTERVALS:
                raise ValueError("Выбери доступный интервал графика.")
            after = _value(query, "after")
            if after is not None and not re.fullmatch(r"[0-9]{1,16}", after):
                raise ValueError("Некорректное время последней свечи.")
            if include_candles:
                candles = self.market.candles(symbol, interval, 160)
                result["candles"] = [row for row in candles if row["time"] >= int(after)] if after else candles
        if accounting:
            orders = self.engine.paper.open_orders() if compact else self.engine.paper.orders(30)
            result["accounting"] = {"book": self.market.order_book(symbol, 8),
                                    "orders": orders, "leverage": self.engine.leverage}
        return result

    def post(self, path, body):
        if path == "/api/paper/orders":
            mandatory = {"symbol", "action", "kind", "notional"}
            optional = {"limit_price", "trigger_price", "stop_loss", "take_profit", "reward_multiple", "risk_percent",
                        "size_mode", "trigger_by", "request_id"}
            if not mandatory <= body.keys() or body.keys() - mandatory - optional:
                raise ValueError("Укажи контракт, направление, тип и объём ордера.")
            return self.engine.paper.place(
                self.market_symbol(body["symbol"]), body["action"], body["kind"], body["notional"], self.engine.leverage,
                **{name: body[name] for name in optional if name in body},
            )
        cancel = re.fullmatch(rf"/api/paper/orders/{ROUTE_ID}/cancel", path)
        if cancel:
            return self.engine.paper.cancel(cancel[1])
        return super().post(path, body)


class MiniHandler(TerminalHandler):
    allowed_assets = frozenset(("/", *(f"/{name}" for name in MINI_FILES)))

    def _frontend_api_request(self):
        return (self.server.frontend_origin and urlsplit(self.path).path.startswith("/api/")
                and self.headers.get_all("Origin", []) == [self.server.frontend_origin])

    def do_OPTIONS(self):
        try:
            if not self._frontend_api_request():
                raise ApiError(HTTPStatus.FORBIDDEN, "Разрешён интерфейс мини-приложения.")
            if self.headers.get("Access-Control-Request-Method") not in ("GET", "POST"):
                raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, "Метод недоступен.")
            self._check_host(preflight=True)
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", self.server.frontend_origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "300")
            self.send_header("Vary", "Origin, Access-Control-Request-Method, Access-Control-Request-Headers")
            self.end_headers()
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})

    def do_GET(self):
        if self.path.partition("?")[0] != "/api/mini/live":
            return super().do_GET()
        slots = self.server.app.event_slots
        started = acquired = False
        try:
            self._check_host()
            if not slots.acquire(blocking=False):
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Поток занят. Повторяем запрос котировок.")
            acquired = True
            query = parse_qs(urlsplit(self.path).query, max_num_fields=20)
            query["compact"] = ["1"]
            previous = {}
            for index in range(LIVE_FRAMES):
                if index:
                    sleep(LIVE_INTERVAL)
                    self._check_host()
                frame = self.server.app.dashboard(query, include_candles=index > 0)
                frame["partial_candles"] = "after" in query
                if len(frame.get("candles", ())) >= 120 or (frame.get("candles") and "after" in query):
                    query["after"] = [str(frame["candles"][max(0, len(frame["candles"])-2)]["time"])]
                query.pop("bootstrap", None)
                for field in ("signals", "trades"):
                    if previous.get(field) == frame[field]:
                        del frame[field]
                    else:
                        previous[field] = frame[field]
                payload = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                if not started:
                    self.response_gzip = self.versioned_asset = False
                    self.streaming = True
                    self.send_response(HTTPStatus.OK)
                    self._headers("text/event-stream; charset=utf-8")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    started = True
                self.wfile.write(b"data: " + payload + b"\n\n")
                self.wfile.flush()
        except ApiError as exc:
            if not started:
                self._json(exc.status, {"error": str(exc)})
        except ValueError as exc:
            if not started:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            LOGGER.exception("Ошибка потока Telegram Mini App")
            if not started:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Поток котировок временно недоступен."})
        finally:
            if acquired:
                slots.release()

    def _check_host(self, *, preflight=False):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            raise ApiError(HTTPStatus.FORBIDDEN, "Открой терминал из Telegram.")
        host = hosts[0].lower()
        endpoint = self.server.api_origin or mini_url(self.server.directory)
        public_host = urlsplit(endpoint).netloc
        protocols = self.headers.get_all("X-Forwarded-Proto", [])
        local = host in self.server.allowed_hosts and not protocols and not self.headers.get("Forwarded")
        if not host or (not local and host != public_host):
            raise ApiError(HTTPStatus.FORBIDDEN, "Адрес терминала изменился. Открой кнопку в боте снова.")
        if not local and protocols != ["https"]:
            raise ApiError(HTTPStatus.FORBIDDEN, "Открой терминал по защищённому адресу HTTPS.")
        expected = f"http://{host}" if local else endpoint
        origins = self.headers.get_all("Origin", [])
        if origins and origins != [expected] and (local or not self._frontend_api_request()):
            raise ApiError(HTTPStatus.FORBIDDEN, "Разрешён интерфейс мини-приложения.")
        path = urlsplit(self.path).path
        if path == "/api/events" or (not path.startswith("/api/") and path not in self.allowed_assets):
            raise ApiError(HTTPStatus.NOT_FOUND, "Страница не найдена.")
        if path.startswith("/api/") and not preflight:
            authorization = self.headers.get_all("Authorization", [])
            user = authenticated_user(authorization[0][4:], self.server.auth_key) if (
                len(authorization) == 1 and authorization[0].startswith("tma ")
            ) else None
            if user is None:
                raise ApiError(HTTPStatus.UNAUTHORIZED, "Открой мини-приложение кнопкой «Терминал» в Telegram.")
            if user != self.server.owner():
                raise ApiError(HTTPStatus.FORBIDDEN, "Терминал привязан к другому аккаунту Telegram.")

    def _headers(self, content_type):
        self.send_header("Content-Type", content_type)
        cache = "no-store, no-transform" if getattr(self, "streaming", False) else "no-store"
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if self.versioned_asset else cache)
        self.send_header("Vary", "Accept-Encoding, Origin" if self.server.frontend_origin else "Accept-Encoding")
        if self._frontend_api_request():
            self.send_header("Access-Control-Allow-Origin", self.server.frontend_origin)
        if self.response_gzip:
            self.send_header("Content-Encoding", "gzip")
        if self.headers.get_all("X-Forwarded-Proto", []) == ["https"]:
            self.send_header("Strict-Transport-Security", "max-age=86400")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' https://telegram.org; "
                         "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors https://web.telegram.org https://*.telegram.org; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")

    def _send(self, status, content_type, data):
        self.versioned_asset = False
        if status == HTTPStatus.OK and not content_type.startswith("application/json"):
            target = urlsplit(self.path)
            version = ui_revision(self.server.app.assets)
            tag = version.encode()
            if content_type.startswith("text/html"):
                data = data.replace(b'<html lang="ru">',
                                    b'<html lang="ru" data-mini data-live-dashboard data-ui-version="' + tag + b'">', 1)
                data = data.replace(b'<link rel="stylesheet" href="/styles.css">',
                                    b'<link rel="stylesheet" href="/mini.css?v=' + tag + b'">', 1)
                data = data.replace(b'<script type="module" src="/app.js"></script>', b"\n".join((
                    b'<link rel="modulepreload" href="/chart.js?v=' + tag + b'">',
                    b'<link rel="modulepreload" href="/mini-trading.js?v=' + tag + b'">',
                    b'<script defer src="https://telegram.org/js/telegram-web-app.js"></script>',
                    b'<script defer src="/mini-boot.js?v=' + tag + b'"></script>',
                    b'<script type="module" src="/app.js?v=' + tag + b'"></script>',
                )), 1)
                data = data.replace(b'id="mini-startup" hidden', b'id="mini-startup"', 1)
                data = data.replace(b'<div class="workspace">', b'<div class="workspace" hidden>', 1)
            else:
                self.versioned_asset = target.query == f"v={version}"
                if not self.versioned_asset and re.fullmatch(r"v=[a-f0-9]{16}", target.query):
                    self._json(HTTPStatus.GONE, {"error": "Загрузи актуальную версию терминала."})
                    return
                if target.path == "/app.js":
                    for name in (b"chart.js", b"mini-trading.js"):
                        data = data.replace(b'"/' + name + b'"', b'"/' + name + b'?v=' + tag + b'"')
                if target.path == "/mini.css" and self.versioned_asset:
                    data = self.server.app.asset("/styles.css").read_bytes() + b"\n" + data
        encodings = {item.strip() for header in self.headers.get_all("Accept-Encoding", [])
                     for item in header.lower().split(",")}
        self.response_gzip = len(data) >= 1024 and "gzip" in encodings
        if self.response_gzip:
            data = compress(data, compresslevel=3, mtime=0)
        super()._send(status, content_type, data)

    def log_message(self, *_):
        pass


class MiniServer(TerminalServer):
    def __init__(self, port, app, token, directory, *, bind="127.0.0.1", api_origin="", frontend_origin=""):
        super().__init__(port, bind=bind)
        self.RequestHandlerClass = MiniHandler
        self.app = app
        self.auth_key = bot_secret(token)
        self.directory = Path(directory)
        self.api_origin = api_origin
        self.frontend_origin = frontend_origin

    def owner(self):
        path = self.directory / ".telegram.sqlite3"
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT owner FROM identity WHERE id=1").fetchone()
                return row[0] if row else None
        except sqlite3.Error:
            return None


@contextmanager
def running_miniapp(port, app, token, directory, **server_options):
    with MiniServer(port, app, token, directory, **server_options) as server:
        thread = Thread(target=server.serve_forever, name="telegram-mini-http", daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
