"""HTTPS transport for model services with structured Chat Completions."""

import json
import os
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from .bridge import _NoRedirect
from .engine import ProviderError
from .model_provider import MarketModelProvider, structured_output_format

DEFAULT_API_URL = "https://api.openai.com/v1"
API_KEY_ENV = "TRADING_MODEL_API_KEY"
MAX_RESPONSE_BYTES = 65_536


def chat_endpoint(url):
    url = url.strip().rstrip("/")
    if not url or len(url) > 1_024 or any(char.isspace() or not char.isprintable() for char in url):
        raise ValueError("Укажи HTTPS-адрес API модели.")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.port == 0 or "?" in url or "#" in url or "\\" in url):
            raise ValueError
        url.encode("ascii")
    except ValueError:
        raise ValueError("Укажи HTTPS-адрес API без логина, параметров и фрагмента.") from None
    path = parsed.path if parsed.path.endswith("/chat/completions") else f"{parsed.path}/chat/completions"
    return urlunsplit(("https", parsed.netloc.lower(), path, "", ""))


class RemoteModel:
    def __init__(self, url, model, api_key="", *, timeout=75):
        self.endpoint = chat_endpoint(url)
        model = model.strip()
        if not model or len(model) > 150 or any(char.isspace() or not char.isprintable() for char in model):
            raise ValueError("Укажи идентификатор модели из кабинета провайдера.")
        key = api_key.strip() or os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise ValueError(f"Введи API-ключ модели или задай {API_KEY_ENV}.")
        if len(key) > 4_096 or any(not 33 <= ord(char) <= 126 for char in key):
            raise ValueError("В API-ключе есть недопустимые символы.")
        if not 0 < timeout <= 95:
            raise ValueError("Время ожидания API должно составлять от 0 до 95 секунд.")
        self.model = model
        self.model_version = f"api:{urlsplit(self.endpoint).hostname}/{model}"
        self._key = key
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def provider(self, *, risk, knowledge, **options):
        return MarketModelProvider(self, risk=risk, knowledge=knowledge,
                                   name=f"Модель по API · {self.model}", model_version=self.model_version, **options)

    def complete(self, messages, schema):
        # Validate text lengths and citation counts in MarketModelProvider. The
        # portable strict schema uses the common subset supported by gateways.
        properties = {}
        for symbol, contract in schema["properties"].items():
            fields = contract["properties"]
            properties[symbol] = {**contract, "properties": {
                **fields, "reason": {"type": "string"},
                "rules": {"type": "array", "items": fields["rules"]["items"]},
                "facts": {"type": "array", "items": fields["facts"]["items"]},
            }}
        response_schema = {**schema, "properties": properties}
        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": structured_output_format(response_schema),
        }
        if (urlsplit(self.endpoint).hostname in {"polza.ai", "api.polza.ai"}
                and self.model == "google/gemini-3.8-flash"):
            # Gemini's reasoning shares the output budget with the trading decision.
            payload.update(max_tokens=4096, reasoning={"effort": "low", "exclude": True})
        else:
            payload["max_completion_tokens"] = 1800
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = Request(self.endpoint, body, headers={
            "Authorization": f"Bearer {self._key}", "Content-Type": "application/json", "Accept": "application/json",
        })
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            message = {
                400: "API отклонил запрос. Проверь модель и поддержку структурированного JSON.",
                401: "API не принял ключ.",
                402: "API сообщил о недостаточном балансе.",
                403: "API не разрешил доступ к этой модели.",
                404: "API не нашёл модель или адрес.",
                429: "API сообщил об ограничении запросов или исчерпании квоты.",
            }.get(exc.code, f"API модели вернул HTTP {exc.code}.")
            exc.close()
            raise ProviderError(message) from None
        except (URLError, OSError, HTTPException):
            raise ProviderError("Нет ответа от API модели. Проверь HTTPS-адрес и сеть.") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise ProviderError("Ответ API модели превышает 64 КиБ.")
        try:
            choice = json.loads(data)["choices"][0]
            finish = choice["finish_reason"]
            message = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            raise ProviderError("Ответ API не соответствует формату Chat Completions.") from None
        if finish == "length":
            raise ProviderError("API не вернул завершённое решение. Достигнут лимит токенов.")
        if not isinstance(message, dict):
            raise ProviderError("Ответ API не содержит сообщения модели.")
        if finish != "stop" or message.get("refusal"):
            raise ProviderError("API остановил генерацию до завершения решения.")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("API вернул пустой текст ответа.")
        content = content.strip()
        fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", content, re.IGNORECASE | re.DOTALL)
        if fenced:
            content = fenced.group(1)
        try:
            result = json.loads(content)
        except (ValueError, RecursionError):
            raise ProviderError("Текст ответа API не удалось разобрать как JSON.") from None
        if not isinstance(result, dict):
            raise ProviderError("В ответе API ожидается один JSON-объект.")
        return result
