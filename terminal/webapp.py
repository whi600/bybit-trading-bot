"""Loopback HTTP API and static user interface."""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import time
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import parse_qs, unquote, urlsplit

from .engine import RecordNotFound
from .market import HISTORY_LIMIT, INTERVALS, market_symbols

MAX_BODY = 16_384
LOGGER = logging.getLogger(__name__)
ROUTE_ID = r"([A-Za-z0-9_-]{1,80})"


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def _limit(query: Mapping[str, list[str]], default: int, maximum: int = 500) -> int:
    try:
        limit = int(_value(query, "limit") or default)
    except ValueError as exc:
        raise ValueError("Лимит записей должен быть целым числом.") from exc
    if not 1 <= limit <= maximum:
        raise ValueError(f"Лимит записей должен быть от 1 до {maximum}.")
    return limit


def _value(query: Mapping[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


class TerminalApplication:
    def __init__(self, market, engine, assets: Path, mode: str) -> None:
        self.market = market
        self.engine = engine
        self.assets = assets.resolve()
        self.mode = mode
        self.symbols = market_symbols(mode)
        self.event_slots = BoundedSemaphore(3)

    def market_symbol(self, value):
        if value not in self.symbols:
            raise ValueError("Выбери доступный контракт для текущего источника.")
        return value

    def health(self, status: dict | None = None) -> dict:
        status = self.engine.status() if status is None else status
        market = self.market.health()
        return {"ok": bool(market.get("fresh")), "market": market,
                "provider": status["provider"], "server_ts": status["server_ts"]}

    def settings(self) -> dict:
        settings = self.engine.settings()
        risk = settings.get("risk", {})
        return {**settings, "mode": self.mode, "symbols": self.symbols, "intervals": INTERVALS,
                "entry_ttl_seconds": settings.get("entry_ttl_seconds"), "fee_bps": risk.get("fee_bps"),
                "slippage_bps": risk.get("slippage_bps"),
                "position_notional": settings.get("capital", {}).get("max_notional_usdt", risk.get("quote_notional")),
                "public_api_only": True, "knowledge_ready": self.engine.continuous,
                "knowledge_version": getattr(self.engine.provider, "knowledge_version", ""),
                "provider": self.engine.status()["provider"]}

    def get(self, path: str, query: Mapping[str, list[str]]) -> dict:
        engine = self.engine
        session_id = _value(query, "session_id")
        match path:
            case "/api/health":
                return self.health()
            case "/api/status":
                return engine.status()
            case "/api/settings":
                return self.settings()
            case "/api/strategies":
                return engine.strategies()
            case "/api/market/relative-watchlist":
                return self.market.relative_watchlist()
            case "/api/sessions":
                return {"items": engine.list_sessions(limit=_limit(query, 30))}
            case "/api/signals":
                symbol = _value(query, "symbol")
                action = _value(query, "action") or None
                if action not in (None, "LONG", "SHORT", "WAIT"):
                    raise ValueError("Неизвестный тип решения.")
                return {"items": engine.list_signals(session_id=session_id, symbol=symbol,
                                                     limit=_limit(query, 100), action=action,
                                                     confirmed_only=_value(query, "confirmed") == "1")}
            case "/api/trades":
                symbol = _value(query, "symbol")
                return {"items": engine.list_trades(session_id=session_id, limit=_limit(query, 100),
                                                     symbol=symbol)}
            case "/api/stats":
                return engine.stats(session_id=session_id)
            case "/api/logs":
                return {"items": engine.logs(limit=_limit(query, 50))}
        market = re.fullmatch(r"/api/market/([^/]+)/(snapshot|candles)", path)
        if market:
            symbol = self.market_symbol(market[1])
            if market[2] == "snapshot":
                return self.market.snapshot(symbol)
            interval = _value(query, "interval") or "1"
            if interval not in INTERVALS:
                raise ValueError(f"Доступные интервалы в минутах: {', '.join(INTERVALS)}.")
            return {"items": self.market.candles(symbol, interval, _limit(query, 120, maximum=HISTORY_LIMIT)),
                    "symbol": symbol, "interval": interval}
        signal = re.fullmatch(rf"/api/signals/{ROUTE_ID}", path)
        if signal:
            return engine.signal(signal[1])
        session = re.fullmatch(rf"/api/sessions/{ROUTE_ID}(?:/(report))?", path)
        if session:
            if session[2]:
                return engine.session_report(session[1])
            return engine.session(session[1])
        raise ApiError(HTTPStatus.NOT_FOUND, "Такого маршрута нет.")

    def post(self, path: str, body: dict) -> dict:
        if path == "/api/strategies/select":
            if set(body) != {"strategy"}:
                raise ValueError("Укажи стратегию")
            return self.engine.choose_strategy(body["strategy"])
        if path == "/api/settings/capital":
            if set(body) == {"leverage"}:
                self.engine.update_leverage(body["leverage"])
            elif set(body) == {"balance_usdt", "leverage"}:
                self.engine.update_capital(body["balance_usdt"], body["leverage"])
            else:
                raise ValueError("Укажите баланс в USDT и плечо")
            return self.settings()
        if path == "/api/sessions/start":
            return self.engine.start_session()
        session = re.fullmatch(rf"/api/sessions/{ROUTE_ID}/(pause|resume|stop)", path)
        if session:
            actions = {"pause": self.engine.pause_session, "resume": self.engine.resume_session,
                       "stop": self.engine.stop_session}
            return actions[session[2]](session[1])
        signal = re.fullmatch(rf"/api/signals/{ROUTE_ID}/confirm", path)
        if signal:
            return self.engine.confirm_entry(signal[1], price=body.get("price"))
        trade = re.fullmatch(rf"/api/trades/{ROUTE_ID}/close", path)
        if trade:
            return self.engine.close_trade(trade[1])
        raise ApiError(HTTPStatus.NOT_FOUND, "Такого маршрута нет.")

    def asset(self, path: str) -> Path:
        if path == "/":
            path = "/index.html"
        candidate = (self.assets / path.lstrip("/")).resolve()
        if not candidate.is_relative_to(self.assets) or not candidate.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "Файл не найден.")
        return candidate


class TerminalServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, port: int, *, bind: str = "127.0.0.1") -> None:
        self.app: TerminalApplication
        super().__init__((bind, port), TerminalHandler)
        self.allowed_hosts = frozenset({f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"})
        if self.server_port == 80:
            self.allowed_hosts |= {"127.0.0.1", "localhost"}

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


class TerminalHandler(BaseHTTPRequestHandler):
    server: TerminalServer
    server_version = "LocalTerminal"
    sys_version = ""

    def do_GET(self) -> None:
        self._route()

    def do_HEAD(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def _route(self) -> None:
        try:
            self._check_host()
            target = urlsplit(self.path)
            path = unquote(target.path, errors="strict")
            if not path.startswith("/") or target.scheme or target.netloc or "\0" in path:
                raise ValueError("Некорректный URL.")
            app = self.server.app
            if self.command == "POST":
                if not path.startswith("/api/"):
                    raise ApiError(HTTPStatus.NOT_FOUND, "Такого маршрута нет.")
                self._json(HTTPStatus.OK, app.post(path, self._body()))
            elif path == "/api/events" and self.command == "GET":
                self._events()
            elif path.startswith("/api/"):
                query = parse_qs(target.query, max_num_fields=20)
                self._json(HTTPStatus.OK, app.get(path, query))
            else:
                asset = app.asset(path)
                mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
                if asset.suffix in {".html", ".css", ".js", ".svg"}:
                    mime += "; charset=utf-8"
                self._send(HTTPStatus.OK, mime, asset.read_bytes())
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except RecordNotFound as exc:
            self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc) or "Некорректный запрос."})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:
            LOGGER.exception("Необработанная ошибка локального API")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Внутренняя ошибка терминала. Подробности в консоли."})

    def _check_host(self) -> None:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.allowed_hosts:
            raise ApiError(HTTPStatus.FORBIDDEN, "Разрешены только локальные запросы.")
        origins = self.headers.get_all("Origin", [])
        same_origin = not origins or origins == [f"http://{hosts[0].lower()}"]
        if not same_origin or self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ApiError(HTTPStatus.FORBIDDEN, "Открой терминал по его локальному адресу.")

    def _body(self) -> dict:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
            raise ValueError("Некорректная длина запроса.")
        if lengths and not (lengths[0].isascii() and lengths[0].isdigit() and len(lengths[0]) <= 10):
            raise ValueError("Некорректная длина запроса.")
        length = int(lengths[0]) if lengths else 0
        if length > MAX_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Слишком большой запрос.")
        if length == 0:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Для запроса нужен JSON.")
        try:
            value = json.loads(self.rfile.read(length), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Некорректный JSON.") from exc
        if not isinstance(value, dict):
            raise ValueError("Тело запроса должно быть JSON-объектом.")
        return value

    def _events(self) -> None:
        slots = self.server.app.event_slots
        if not slots.acquire(blocking=False):
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Достигнут лимит локальных подключений к потоку событий.")
        try:
            self.send_response(HTTPStatus.OK)
            self._headers("text/event-stream; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"retry: 2000\n\n")
            # Bound server resources; browsers reconnect automatically when the stream ends.
            for index in range(15):
                if index:
                    time.sleep(2)
                status = self.server.app.engine.status()
                event = {"status": status, "health": self.server.app.health(status)}
                data = json.dumps(event, ensure_ascii=False, allow_nan=False).encode("utf-8")
                self.wfile.write(b"event: status\ndata: " + data + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:
            LOGGER.exception("Ошибка потока событий")
        finally:
            slots.release()

    def _json(self, status: HTTPStatus, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", data)

    def _headers(self, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")

    def _send(self, status: HTTPStatus, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self._headers(content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        LOGGER.debug(format, *args)


def _reject_constant(value: str):
    raise ValueError(f"Неконечное значение {value}.")
