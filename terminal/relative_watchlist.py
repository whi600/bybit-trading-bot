"""Read-only screen for unusually large altcoin moves relative to Bitcoin."""

from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from math import isfinite
from threading import Lock, Thread
from time import time_ns

from .bybit_public import public
from .sercrypto_core import crypto_perpetual


H4_MS = 4 * 60 * 60_000
DAY_MS = 6 * H4_MS
MIN_ALT_MOVE = Decimal(".05")
MAX_BTC_MOVE = Decimal(".02")
MIN_GAP = Decimal(".04")
UNIVERSE_SIZE = 40
REFERENCE_SYMBOLS = ("SUSHIUSDT", "GALAUSDT", "INJUSDT", "SOLUSDT", "XRPUSDT")
DATA_ERRORS = (OSError, ValueError, InvalidOperation, KeyError, IndexError, TypeError)


def now_ms():
    return time_ns() // 1_000_000


def change_from_closed_candles(rows, closed_at):
    required = set(range(closed_at - 7 * H4_MS, closed_at, H4_MS))
    closes = {}
    for row in rows:
        at = int(row[0])
        if at in required:
            value = Decimal(str(row[4]))
            if at in closes or not value.is_finite() or value <= 0:
                raise ValueError("Повреждённая история H4")
            closes[at] = value
    if closes.keys() != required:
        raise ValueError("Нужны семь закрытых свечей H4 подряд")
    return closes[closed_at - H4_MS] / closes[closed_at - 7 * H4_MS] - 1


def relative_move(symbol, alt, btc, turnover):
    difference = alt - btc
    if abs(btc) > MAX_BTC_MOVE or abs(alt) < MIN_ALT_MOVE:
        return None
    if (difference if alt > 0 else -difference) < MIN_GAP:
        return None
    return {"symbol": symbol, "change_pct": float(alt * 100), "excess_pp": float(difference * 100),
            "turnover_usdt": turnover}


class RelativeWatchlist:
    def __init__(self, source, *, request=public, clock=now_ms):
        self.source = source
        self._request = request
        self._clock = clock
        self._lock = Lock()
        self._latest = None
        self._pending = False
        self._closed = False
        self._retry_at = 0
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="altcoin-watchlist")

    def close(self):
        with self._lock:
            self._closed = True
            self._pool.shutdown(wait=False, cancel_futures=True)

    def snapshot(self):
        empty = {"items": [], "as_of": None, "btc_change_pct": None, "screened": 0, "universe": 0}
        if self.source != "bybit":
            return {**empty, "status": "replay"}
        with self._lock:
            now = self._clock()
            bucket = now // H4_MS * H4_MS
            latest = self._latest
            if latest and latest["as_of"] == bucket:
                return {**latest, "items": [dict(item) for item in latest["items"]]}
            if not self._closed and not self._pending and now >= self._retry_at:
                self._pending = True
                Thread(target=self._refresh, daemon=True, name="altcoin-watchlist-coordinator").start()
            if latest:
                return {**latest, "status": "stale", "items": [dict(item) for item in latest["items"]]}
            return {**empty, "status": "loading" if self._pending else "unavailable"}

    def _public(self, endpoint, **params):
        return self._request(endpoint, category="linear", **params)

    def _contracts(self, at):
        symbols = set()
        cursor = ""
        visited = set()
        while cursor not in visited:
            visited.add(cursor)
            data = self._public("instruments-info", status="Trading", limit=1000, cursor=cursor)["result"]
            for row in data["list"]:
                if crypto_perpetual(row) and row.get("status") == "Trading" and int(row["launchTime"]) <= at - 3 * DAY_MS:
                    symbols.add(row["symbol"])
            cursor = data.get("nextPageCursor")
            if not cursor:
                return symbols - {"BTCUSDT", "ETHUSDT"}
        raise ValueError("Биржа повторила страницу контрактов")

    def _change(self, symbol, at):
        response = self._public("kline", symbol=symbol, interval=240,
                                start=at - 7 * H4_MS, end=at - 1, limit=7)
        return change_from_closed_candles(response["result"]["list"], at)

    def _scan(self):
        tickers = self._public("tickers")
        observed = int(tickers["time"])
        if abs(observed - self._clock()) > 30_000:
            raise ValueError("Устарел список инструментов Bybit")
        at = observed // H4_MS * H4_MS
        contracts = self._contracts(at)
        turnover = {}
        for row in tickers["result"]["list"]:
            if row["symbol"] in contracts:
                try:
                    value = float(row["turnover24h"])
                except (KeyError, TypeError, ValueError):
                    continue
                if value > 0 and isfinite(value):
                    turnover[row["symbol"]] = value
        ranked = sorted(turnover, key=lambda symbol: (-turnover[symbol], symbol))
        chosen = [symbol for symbol in REFERENCE_SYMBOLS if symbol in turnover]
        chosen.extend(symbol for symbol in ranked if symbol not in REFERENCE_SYMBOLS)
        chosen = chosen[:UNIVERSE_SIZE]
        btc = self._change("BTCUSDT", at)
        result = {"as_of": at, "status": "ready", "btc_change_pct": float(btc * 100),
                  "universe": len(chosen), "screened": 0, "items": []}
        if abs(btc) > MAX_BTC_MOVE:
            result["status"] = "btc_active"
            return result
        jobs = {self._pool.submit(self._change, symbol, at): symbol for symbol in chosen}
        for work in as_completed(jobs):
            symbol = jobs[work]
            try:
                change = work.result()
            except (*DATA_ERRORS, CancelledError):
                continue
            result["screened"] += 1
            if match := relative_move(symbol, change, btc, turnover[symbol]):
                result["items"].append(match)
        if result["screened"] < result["universe"]:
            result["status"] = "partial"
        result["items"].sort(key=lambda row: (-abs(row["excess_pp"]), -row["turnover_usdt"], row["symbol"]))
        return result

    def _refresh(self):
        result = None
        try:
            result = self._scan()
        except (*DATA_ERRORS, RuntimeError):
            pass
        finally:
            with self._lock:
                if result is not None and not self._closed:
                    self._latest = result
                elif not self._closed:
                    self._retry_at = self._clock() + 60_000
                self._pending = False
