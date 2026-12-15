"""Telegram Bot API transport and a private, local pairing journal."""

from hashlib import sha256
from http import HTTPStatus
import json
import os
import re
from secrets import token_urlsafe
import sqlite3
from time import time

import requests

API_ORIGIN = "https://api.telegram.org"
TOKEN = re.compile(r"[1-9][0-9]{4,20}:[A-Za-z0-9_-]{20,128}\Z")
PAIR_SECONDS = 10 * 60


class TelegramError(RuntimeError):
    def __init__(self, reason, code=None, retry_after=None):
        super().__init__(reason)
        self.code = code
        self.retry_after = retry_after


class TelegramAPI:
    def __init__(self, token):
        if not TOKEN.fullmatch(token):
            raise TelegramError("Токен отличается от формата BotFather.")
        self._url = f"{API_ORIGIN}/bot{token}/"
        self._http = requests.Session()
        self._poll_http = requests.Session()

    def close(self):
        self._http.close()
        self._poll_http.close()

    def call(self, method, *, body=None, files=None, wait=0):
        try:
            http = self._poll_http if method == "getUpdates" else self._http
            res = http.post(self._url + method, json=body if files is None else None,
                            data=body if files else None, files=files,
                            timeout=(5, wait + 7), allow_redirects=False)
            data = res.json()
        except (requests.RequestException, ValueError):
            raise TelegramError("Не удалось получить ответ Telegram.") from None
        if not isinstance(data, dict):
            raise TelegramError("Telegram вернул неожиданный формат.")
        if res.status_code != HTTPStatus.OK or data.get("ok") is not True:
            code = data.get("error_code")
            if type(code) is not int:
                code = res.status_code
            cause = {401: "Telegram отклонил токен бота.",
                     403: "Telegram отклонил отправку в этот чат.",
                     409: "Бот уже работает через другой процесс или вебхук.",
                     429: "Telegram попросил временно снизить частоту запросов."}.get(code,
                                                                                   "Telegram отклонил запрос.")
            params = data.get("parameters")
            retry = params.get("retry_after") if isinstance(params, dict) else None
            raise TelegramError(cause, code, retry if type(retry) is int and retry > 0 else None)
        return data.get("result")

    def identity(self):
        info = self.call("getMe")
        if not isinstance(info, dict) or type(info.get("id")) is not int or not info.get("username"):
            raise TelegramError("Не удалось определить имя бота.")
        return info

    def updates(self, offset):
        result = self.call("getUpdates", body={"offset": offset, "timeout": 8, "limit": 30,
                                               "allowed_updates": ["message", "callback_query"]}, wait=8)
        if not isinstance(result, list):
            raise TelegramError("Telegram вернул некорректный список событий.")
        return result


class BotState:
    def __init__(self, path, *, clock=time):
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path)
        self.clock = clock
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS identity (
                id INTEGER PRIMARY KEY CHECK(id=1), bot INTEGER NOT NULL,
                owner INTEGER, pair_hash TEXT, expiry REAL, offset INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.db.execute("CREATE TABLE IF NOT EXISTS delivered_alerts (key TEXT PRIMARY KEY)")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS telegram_replies (
                id INTEGER PRIMARY KEY, body TEXT NOT NULL, photo BLOB
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS closed_alert_cursor (
                source TEXT PRIMARY KEY, event_id INTEGER NOT NULL
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS hosting_renewal (
                id INTEGER PRIMARY KEY CHECK(id=1), deadline INTEGER NOT NULL
            )
        """)

    def close(self):
        self.db.close()

    def bind_bot(self, bot_id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO identity(id,bot) VALUES(1,?)", (bot_id,))
            stored = self.db.execute("SELECT bot FROM identity WHERE id=1").fetchone()[0]
            if stored != bot_id:
                raise ValueError("Этот каталог уже связан с другим ботом. Для нового бота нужен отдельный каталог состояния.")

    @property
    def owner(self):
        return self.db.execute("SELECT owner FROM identity WHERE id=1").fetchone()[0]

    @property
    def offset(self):
        return self.db.execute("SELECT offset FROM identity WHERE id=1").fetchone()[0]

    def advance(self, offset):
        with self.db:
            self.db.execute("UPDATE identity SET offset=MAX(offset,?) WHERE id=1", (offset,))

    def queue_reply(self, body, photo):
        with self.db:
            self.db.execute("INSERT INTO telegram_replies(body,photo) VALUES(?,?)",
                            (json.dumps(body, ensure_ascii=False), photo))

    def queued_replies(self):
        return [(key, json.loads(body), photo) for key, body, photo in self.db.execute(
            "SELECT id,body,photo FROM telegram_replies ORDER BY id LIMIT 15",
        )]

    def remove_reply(self, key):
        with self.db:
            self.db.execute("DELETE FROM telegram_replies WHERE id=?", (key,))

    def closed_cursor(self, source):
        row = self.db.execute("SELECT event_id FROM closed_alert_cursor WHERE source=?", (source,)).fetchone()
        return row[0] if row else 0

    def advance_closed_cursor(self, source, event_id):
        with self.db:
            self.db.execute("INSERT INTO closed_alert_cursor VALUES(?,?) ON CONFLICT(source) DO UPDATE "
                            "SET event_id=MAX(closed_alert_cursor.event_id,excluded.event_id)", (source, event_id))

    def delivered(self, key):
        return self.db.execute("SELECT 1 FROM delivered_alerts WHERE key=?", (key,)).fetchone() is not None

    def mark_delivered(self, key):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO delivered_alerts VALUES (?)", (key,))

    @property
    def hosting_deadline(self):
        row = self.db.execute("SELECT deadline FROM hosting_renewal WHERE id=1").fetchone()
        return row[0] if row else None

    def set_hosting_deadline(self, deadline):
        with self.db:
            self.db.execute(
                "INSERT INTO hosting_renewal VALUES (1,?) ON CONFLICT(id) DO UPDATE SET deadline=excluded.deadline",
                (deadline,),
            )

    def issue_pair(self):
        code = token_urlsafe(18)
        digest = sha256(code.encode()).hexdigest()
        with self.db:
            changed = self.db.execute(
                "UPDATE identity SET pair_hash=?,expiry=? WHERE id=1 AND owner IS NULL",
                (digest, self.clock() + PAIR_SECONDS),
            ).rowcount
        return code if changed else ""

    def consume_pair(self, code, user_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{24}", code) or type(user_id) is not int or user_id <= 0:
            return False
        with self.db:
            updated = self.db.execute(
                "UPDATE identity SET owner=?,pair_hash=NULL,expiry=NULL WHERE id=1 AND "
                "owner IS NULL AND pair_hash=? AND expiry>=?",
                (user_id, sha256(code.encode()).hexdigest(), self.clock()),
            )
        return updated.rowcount == 1
