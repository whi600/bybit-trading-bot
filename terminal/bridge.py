"""HTTP transport for an optional local decision service."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalDecisionProvider:
    """Send a single cycle to a separately managed localhost service."""

    def __init__(self, url: str, *, timeout: float = 100.0) -> None:
        parsed = urlsplit(url)
        host = parsed.hostname
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host or "").is_loopback
        except ValueError:
            loopback = False
        port = parsed.port
        if (parsed.scheme != "http" or not loopback or parsed.username is not None
                or parsed.fragment or port == 0 or not parsed.path.strip("/")):
            raise ValueError("Укажи локальный HTTP-адрес с путём, например http://127.0.0.1:8090/decide.")
        if not 0 < timeout <= 105:
            raise ValueError("Тайм-аут сервиса решений должен быть от 0 до 105 секунд.")
        self.url = url
        self.timeout = timeout
        self.name = "Локальный сервис решений"
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def decide(self, snapshots: Mapping[str, dict[str, Any]]) -> Mapping[str, Any]:
        body = json.dumps({"snapshots": dict(snapshots)}, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = Request(self.url, body, headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                data = response.read(65_537)
        except (HTTPError, URLError, OSError) as exc:
            raise RuntimeError("Локальный сервис решений не ответил успешно.") from exc
        if len(data) > 65_536:
            raise ValueError("Ответ сервиса решений превышает 64 КиБ.")
        payload = json.loads(data)
        decisions = payload.get("decisions") if isinstance(payload, dict) else None
        if not isinstance(decisions, dict) or set(decisions) != set(snapshots):
            raise ValueError("Сервис решений должен вернуть по одному решению на каждый символ цикла.")
        return decisions
