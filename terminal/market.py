"""Public Bybit market data and a deterministic, synthetic local feed."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache, partial
from http.client import HTTPException
import json
import logging
import math
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .bybit_public import instrument_lot
from .level_hold import LevelTape, SYMBOLS as LEVEL_SYMBOLS
from .relative_watchlist import RelativeWatchlist


SYMBOLS = ("BTCUSDT", "ETHUSDT")
BYBIT_SYMBOLS = (*SYMBOLS, *LEVEL_SYMBOLS)
INTERVALS = ("1", "3", "5", "15", "30", "60")
HISTORY_LIMIT = 240
TRADE_LIMIT = 5000
QUOTE_LIMIT = 40_000
QUOTE_WINDOW_MS = 10 * 60_000
QUOTE_BUCKET_MS = 5_000
MAX_AGE_MS = 10_000
DEPTH_IDLE_SECONDS = 12
MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS
ZERO = Decimal(0)
MIN_MARKET_NUMBER = Decimal("1e-18")
MAX_MARKET_NUMBER = Decimal("1e18")
BYBIT_REST = "https://api.bybit.com/v5/market/kline"
BYBIT_WS = "wss://stream.bybit.com/v5/public/linear"
LOGGER = logging.getLogger(__name__)


def market_symbols(source):
    return BYBIT_SYMBOLS if source == "bybit" else SYMBOLS


def _now_ms():
    return time.time_ns() // 1_000_000


def _decimal(value, *, allow_zero=False):
    if isinstance(value, bool):
        raise ValueError("Ожидалось число")
    return _market_decimal(str(value), allow_zero)


@lru_cache(maxsize=4096)
def _market_decimal(text, allow_zero):
    number = Decimal(text)
    if not number.is_finite() or number < 0 or (not allow_zero and not number):
        raise ValueError("Некорректное значение в рыночных данных")
    # Keep quantities representable as ordinary JSON numbers.
    if number > MAX_MARKET_NUMBER or (number and number < MIN_MARKET_NUMBER):
        raise ValueError("Значение вне диапазона рыночных данных")
    return number


def _number(value):
    return None if value is None else float(value)


@dataclass(frozen=True)
class Candle:
    time: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    confirmed: bool

    @classmethod
    def parse(cls, start, opening, high, low, close, volume, confirmed, interval):
        start = int(start)
        opening, high, low, close = map(_decimal, (opening, high, low, close))
        if start <= 0 or start % (int(interval) * MINUTE_MS) or type(confirmed) is not bool:
            raise ValueError("Некорректная граница свечи")
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise ValueError("Некорректные уровни OHLC")
        return cls(start, opening, high, low, close, _decimal(volume, allow_zero=True), confirmed)

    def public(self):
        return {
            "time": self.time, "open": float(self.open), "high": float(self.high),
            "low": float(self.low), "close": float(self.close), "volume": float(self.volume),
            "confirmed": self.confirmed,
        }


@dataclass(frozen=True)
class Trade:
    id: str
    time: int
    received_at: int
    price: Decimal
    quantity: Decimal
    side: str

    def public(self):
        return {
            "id": self.id, "time": self.time, "received_at": self.received_at,
            "price": float(self.price), "quantity": float(self.quantity), "side": self.side,
        }


@dataclass(frozen=True)
class Quote:
    ts: int
    received_at: int
    bid: Decimal
    ask: Decimal
    price: Decimal
    mark: Decimal | None = None

    def public(self):
        result = {"ts": self.ts, "received_at": self.received_at, "bid": float(self.bid),
                  "ask": float(self.ask), "price": float(self.price)}
        if self.mark is not None:
            result["mark_price"] = float(self.mark)
        return result


@dataclass
class OrderBook:
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    update_id: int = 0
    exchange_ts: int = 0
    received_at: int = 0

    def apply(self, payload, message_type, exchange_ts, received_at):
        update_id = int(payload["u"])
        if message_type not in ("snapshot", "delta") or update_id < 1:
            raise ValueError("Некорректное обновление стакана")
        delta = message_type == "delta" and update_id != 1
        if delta and (not self.update_id or update_id <= self.update_id or exchange_ts < self.exchange_ts):
            return False
        bids = self._updated_side(self.bids if delta else {}, payload["b"], reverse=True)
        asks = self._updated_side(self.asks if delta else {}, payload["a"], reverse=False)
        self.bids, self.asks = bids, asks
        self.update_id = update_id
        self.exchange_ts = exchange_ts
        self.received_at = received_at
        return True

    @staticmethod
    def _updated_side(current, updates, *, reverse):
        if not updates and len(current) <= 50:
            return current
        levels = current.copy()
        added = False
        for price, size in updates:
            price, size = _decimal(price), _decimal(size, allow_zero=True)
            if size:
                if price not in levels:
                    added = True
                levels[price] = size
            else:
                levels.pop(price, None)
        # Updating sizes and removing levels preserves the existing price order.
        if (added and len(levels) > 1) or len(levels) > 50:
            return dict(sorted(levels.items(), reverse=reverse)[:50])
        return levels

    def top(self):
        return next(iter(self.bids), None), next(iter(self.asks), None)

    def imbalance(self):
        bid_qty = sum(list(self.bids.values())[:5], ZERO)
        ask_qty = sum(list(self.asks.values())[:5], ZERO)
        return (bid_qty - ask_qty) / (bid_qty + ask_qty) if bid_qty and ask_qty else None

    def top_imbalance(self):
        bid, ask = self.top()
        if bid is None or ask is None or bid >= ask:
            return None
        buys, sells = self.bids[bid], self.asks[ask]
        return (buys - sells) / (buys + sells)


@dataclass
class SymbolMarket:
    candles: dict = field(default_factory=lambda: {interval: {} for interval in INTERVALS})
    book: OrderBook = field(default_factory=OrderBook)
    ticker: dict = field(default_factory=dict)
    ticker_seq: int = 0
    ticker_ts: int = 0
    ticker_received_at: int = 0
    trades: deque = field(default_factory=deque)
    quotes: deque = field(default_factory=lambda: deque(maxlen=QUOTE_LIMIT))
    trade_ids: set = field(default_factory=set)
    latest_trade: Trade | None = None
    history_limits: dict = field(default_factory=dict)

    def reset_streams(self):
        self.book = OrderBook()
        self.ticker = {}
        self.ticker_seq = 0
        self.ticker_ts = self.ticker_received_at = 0
        self.latest_trade = None

    def add_candle(self, interval, candle, exchange_ts):
        candles = self.candles[interval]
        previous = candles.get(candle.time)
        if previous:
            prior_candle, prior_ts = previous
            if (prior_candle.confirmed and not candle.confirmed) or exchange_ts < prior_ts:
                return False
        candles[candle.time] = (candle, exchange_ts)
        if len(candles) > self.history_limits.get(interval, HISTORY_LIMIT):
            candles.pop(min(candles))
        return candle.time in candles and (not previous or candle != previous[0])

    def add_trade(self, trade):
        if trade.id in self.trade_ids:
            return
        if len(self.trades) >= TRADE_LIMIT:
            self.trade_ids.remove(self.trades.popleft().id)
        self.trades.append(trade)
        self.trade_ids.add(trade.id)
        if not self.latest_trade or trade.time >= self.latest_trade.time:
            self.latest_trade = trade

    def apply_ticker(self, values, message_type, sequence, exchange_ts, received_at):
        if message_type == "delta":
            if not self.ticker or sequence <= self.ticker_seq or exchange_ts < self.ticker_ts:
                return
            ticker = self.ticker.copy()
        else:
            if message_type != "snapshot":
                raise ValueError("Некорректный тип тикера")
            ticker = {}
        for name in ("lastPrice", "markPrice", "indexPrice", "openInterest", "fundingRate", "nextFundingTime",
                     "price24hPcnt", "highPrice24h", "lowPrice24h", "turnover24h", "volume24h", "openInterestValue"):
            value = values.get(name)
            if value not in (None, ""):
                ticker[name] = (
                    _signed_rate(value) if name == "fundingRate"
                    else _signed_rate(value, maximum=1000) if name == "price24hPcnt"
                    else _decimal(value, allow_zero=name in ("openInterest", "openInterestValue", "volume24h", "turnover24h"))
                )
        if "lastPrice" not in ticker:
            raise ValueError("В тикере отсутствует последняя цена")
        self.ticker = ticker
        self.ticker_seq = sequence
        self.ticker_ts = exchange_ts
        self.ticker_received_at = received_at

    def price_quote(self):
        trade = self.latest_trade
        if trade and trade.time >= self.ticker_ts:
            return trade.price, trade.time, trade.received_at
        return self.ticker.get("lastPrice"), self.ticker_ts, self.ticker_received_at

    def record_quote(self):
        bid, ask = self.book.top()
        ts, received_at = self.book.exchange_ts, self.book.received_at
        if bid is None or ask is None or ask <= bid or not -2_000 <= received_at - ts <= MAX_AGE_MS:
            return None
        price, price_ts, _ = self.price_quote()
        if price is None or not 0 <= ts - price_ts <= MAX_AGE_MS:
            price = (bid + ask) / 2
        if self.quotes and ts < self.quotes[-1].ts:
            return None
        mark = self.ticker.get("markPrice") if 0 <= ts - self.ticker_ts <= MAX_AGE_MS else None
        quote = Quote(ts, received_at, bid, ask, price, mark)
        self.quotes.append(quote)
        while self.quotes and ts - self.quotes[0].ts > QUOTE_WINDOW_MS:
            self.quotes.popleft()
        return quote


class MarketArchive:
    """Disk history is bounded to seven days of candles and one day of quote bars."""

    def __init__(self, path, *, read_only=False):
        self.path = Path(path)
        self.read_only = read_only
        if self.read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._last_prune = 0
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT, interval TEXT, time INTEGER,
                    open TEXT, high TEXT, low TEXT, close TEXT, volume TEXT,
                    PRIMARY KEY (symbol, interval, time)
                );
                CREATE INDEX IF NOT EXISTS candles_time ON candles (time);
                CREATE TABLE IF NOT EXISTS quote_bars (
                    symbol TEXT, time INTEGER, open_ts INTEGER, close_ts INTEGER, received_at INTEGER, bid TEXT, ask TEXT,
                    open TEXT, high TEXT, low TEXT, close TEXT, samples INTEGER,
                    PRIMARY KEY (symbol, time)
                );
                CREATE INDEX IF NOT EXISTS quote_bars_time ON quote_bars (time);
            """)
        self.prune(_now_ms())

    def _connect(self):
        if self.read_only:
            return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        return sqlite3.connect(self.path, timeout=3)

    def write_candles(self, symbol, interval, candles):
        values = [(symbol, interval, bar.time, str(bar.open), str(bar.high), str(bar.low),
                   str(bar.close), str(bar.volume)) for bar in candles if bar.confirmed]
        if not values:
            return
        with closing(self._connect()) as db, db:
            db.executemany("INSERT OR REPLACE INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        self.prune(_now_ms())

    def read_candles(self, symbol, interval, since_ms, until_ms, limit):
        with closing(self._connect()) as db:
            values = db.execute("""
                SELECT time, open, high, low, close, volume FROM candles
                WHERE symbol = ? AND interval = ? AND time BETWEEN ? AND ?
                ORDER BY time DESC LIMIT ?
            """, (symbol, interval, since_ms, until_ms, limit)).fetchall()
        return [Candle.parse(*row, True, interval) for row in reversed(values)]

    def write_quote_bar(self, symbol, bar):
        values = (symbol, bar.time, bar.open_ts, bar.close_ts, bar.received_at, str(bar.bid), str(bar.ask),
                  str(bar.open), str(bar.high), str(bar.low), str(bar.close), bar.samples)
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO quote_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values)
        self.prune(_now_ms())

    def read_quote_bars(self, symbol, since_ms, until_ms, limit):
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT time, open_ts, close_ts, received_at, bid, ask, open, high, low, close, samples FROM quote_bars
                WHERE symbol = ? AND close_ts BETWEEN ? AND ?
                ORDER BY time DESC LIMIT ?
            """, (symbol, since_ms, until_ms, limit)).fetchall()
        return [QuoteBar(time, open_ts, close_ts, received_at, *map(Decimal, prices), samples).public()
                for time, open_ts, close_ts, received_at, *prices, samples in reversed(rows)]

    def prune(self, now):
        if self.read_only or now - self._last_prune < 3_600_000:
            return
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM candles WHERE time < ?", (now - 7 * DAY_MS,))
            db.execute("DELETE FROM quote_bars WHERE time < ?", (now - DAY_MS,))
        self._last_prune = now


@dataclass
class QuoteBar:
    time: int
    open_ts: int
    close_ts: int
    received_at: int
    bid: Decimal
    ask: Decimal
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    samples: int

    @classmethod
    def from_quote(cls, quote):
        mid = (quote.bid + quote.ask) / 2
        return cls(quote.ts // QUOTE_BUCKET_MS * QUOTE_BUCKET_MS, quote.ts, quote.ts, quote.received_at,
                   quote.bid, quote.ask, mid, mid, mid, mid, 1)

    def add(self, quote):
        mid = (quote.bid + quote.ask) / 2
        self.high, self.low = max(self.high, mid), min(self.low, mid)
        self.close, self.bid, self.ask = mid, quote.bid, quote.ask
        self.close_ts = quote.ts
        self.received_at = quote.received_at
        self.samples += 1

    def public(self):
        return {"time": self.time, "open_ts": self.open_ts, "ts": self.close_ts, "received_at": self.received_at,
                "bid": float(self.bid), "ask": float(self.ask), "open": float(self.open), "high": float(self.high),
                "low": float(self.low), "close": float(self.close), "price": float(self.close),
                "samples": self.samples}


def _signed_rate(value, *, maximum=1):
    rate = Decimal(str(value))
    if not rate.is_finite() or abs(rate) > maximum:
        raise ValueError("Некорректное относительное изменение")
    return rate


def _ema(prices, length):
    if len(prices) < length:
        return None
    value = sum(prices[:length]) / length
    weight = 2 / (length + 1)
    for price in prices[length:]:
        value += (price - value) * weight
    return value


def _wilder(values, length):
    average = sum(values[:length]) / length
    for value in values[length:]:
        average += (value - average) / length
    return average


def _indicators(candles, state, now, depth_book=None):
    # Signals use confirmed, contiguous history. The open candle is available for charting.
    last_confirmed = candles[-1].time if candles else 0
    for index in range(len(candles) - 1, 0, -1):
        if candles[index].time - candles[index - 1].time != MINUTE_MS:
            candles = candles[index:]
            break
    closes = [float(candle.close) for candle in candles]
    rsi = atr = None
    if len(candles) >= 15:
        pairs = zip(candles, candles[1:])
        changes, true_ranges = [], []
        for previous, current in pairs:
            changes.append(float(current.close - previous.close))
            true_ranges.append(float(max(current.high - current.low,
                                         abs(current.high - previous.close), abs(current.low - previous.close))))
        gain = _wilder([max(0, change) for change in changes], 14)
        loss = _wilder([max(0, -change) for change in changes], 14)
        rsi = 100 * gain / (gain + loss) if gain or loss else 50.0
        atr = _wilder(true_ranges, 14)
    previous_volume = sum(candle.volume for candle in candles[-21:-1]) if len(candles) >= 21 else ZERO
    flow = [trade for trade in state.trades if now - MINUTE_MS <= trade.time <= now + 2_000]
    buys = sum((trade.quantity for trade in flow if trade.side == "Buy"), ZERO)
    quantity = sum((trade.quantity for trade in flow), ZERO)
    return {
        "ema_9": _ema(closes, 9),
        "ema_21": _ema(closes, 21),
        "rsi_14": rsi,
        "atr_14": atr,
        "return_2m_pct": (closes[-1] / closes[-3] - 1) * 100 if len(closes) >= 3 else None,
        "return_5m_pct": (closes[-1] / closes[-6] - 1) * 100 if len(closes) >= 6 else None,
        "return_15m_pct": (closes[-1] / closes[-16] - 1) * 100 if len(closes) >= 16 else None,
        "return_30m_pct": (closes[-1] / closes[-31] - 1) * 100
        if len(closes) >= 31 and candles[-1].time - candles[-31].time == 30 * MINUTE_MS else None,
        "return_60m_pct": (closes[-1] / closes[-61] - 1) * 100
        if len(closes) >= 61 and candles[-1].time - candles[-61].time == 60 * MINUTE_MS else None,
        "volume_ratio": _number(candles[-1].volume * 20 / previous_volume) if previous_volume else None,
        "book_imbalance": _number(depth_book.imbalance()) if depth_book else None,
        "top_queue_imbalance": _number(state.book.top_imbalance()),
        "taker_buy_ratio": _number(buys / quantity) if quantity else None,
        "taker_window_trades": len(flow),
        "history_ready": len(candles) >= 21 and 0 <= now - last_confirmed <= 2 * MINUTE_MS + MAX_AGE_MS,
    }


class MarketFeed:
    """Thread-safe snapshots for the terminal's public linear contracts.

    `replay` synthesizes a market from elapsed seconds. `bybit` uses only public
    endpoints. The CLI uses `websocket-client`, while the desktop supplies Qt's transport.
    """

    def __init__(self, mode="replay", archive_path=None, *, archive_quotes=False, socket_factory=None,
                 history_sizes=None, on_demand_depth=False):
        if mode not in ("replay", "bybit"):
            raise ValueError("Источник должен быть replay или bybit")
        self.source = mode
        self._history_limits = {interval: max(HISTORY_LIMIT, (history_sizes or {}).get(interval, 0)+1)
                                for interval in INTERVALS}
        self._symbols = {symbol: SymbolMarket(history_limits=self._history_limits) for symbol in market_symbols(mode)}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._backfill_requested = threading.Event()
        self._thread = None
        self._backfill_thread = None
        self._history_error = None
        self._status = "stopped"
        self._detail = "Источник остановлен"
        self._archive = None
        self._archive_writer = None
        self._archive_error = None
        self._archive_quotes = archive_quotes
        self._socket_factory = socket_factory
        self._on_demand_depth = on_demand_depth and mode == "bybit"
        self._depth_until = {}
        self._depth_books = {}
        self._quote_bars = {}
        self._lots = {}
        self.level_tape = LevelTape()
        self._chart_worker = None
        self._chart_requests = {}
        self._relative_watchlist = RelativeWatchlist(mode)
        if self.source == "bybit" and archive_path is not None:
            self._restore_archive(archive_path)

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if self._stop.is_set():
                self._relative_watchlist = RelativeWatchlist(self.source)
            self._stop.clear()
            self._status = "starting"
            self._detail = "Подготовка рыночных данных"
            if self._archive:
                jobs, finished = Queue(maxsize=256), threading.Event()
                writer = threading.Thread(target=self._write_archive, args=(jobs, finished), daemon=True,
                                          name="bybit-archive")
                self._archive_writer = jobs, finished, writer
                writer.start()
            worker = self._run_replay if self.source == "replay" else self._run_bybit
            self._thread = threading.Thread(target=worker, daemon=True, name=f"market-{self.source}")
            self._thread.start()
            if self.source == "bybit":
                self._chart_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bybit-alt-history")
                self._chart_requests.clear()
                if self.level_tape.enabled:
                    self._warm_level_charts()
                self._backfill_requested.set()
                self._backfill_thread = threading.Thread(target=self._backfill_bybit, daemon=True,
                                                         name="bybit-candle-history")
                self._backfill_thread.start()
            if self.source == "bybit" and len(self._lots) < len(self._symbols):
                threading.Thread(target=self._load_lots, daemon=True, name="bybit-instruments").start()

    def set_level_tape(self, enabled):
        if self.source != "bybit":
            return
        self.level_tape.enable(enabled)
        if enabled:
            with self._lock:
                if self._chart_worker:
                    self._warm_level_charts()

    def _warm_level_charts(self):
        from .level_chart import WINDOWS

        for symbol in LEVEL_SYMBOLS:
            for interval in WINDOWS:
                self._request_chart_history(symbol, interval, self._state(symbol).candles[interval])

    def _load_lots(self):
        while not self._stop.is_set():
            for symbol in self._symbols:
                if self.instrument_lot(symbol) is not None or self._stop.is_set():
                    continue
                try:
                    lot = instrument_lot("linear", symbol)
                except (OSError, ValueError, KeyError):
                    continue
                with self._lock:
                    self._lots[symbol] = lot
            if all(self.instrument_lot(symbol) is not None for symbol in self._symbols):
                return
            self._stop.wait(30)

    def instrument_lot(self, symbol):
        with self._lock:
            return self._lots.get(symbol)

    def stop(self):
        with self._lock:
            self._stop.set()
            self._backfill_requested.set()
            threads = (self._thread, self._backfill_thread)
            archive_writer = self._archive_writer
            chart_worker, self._chart_worker = self._chart_worker, None
            self._status = "stopped"
            self._detail = "Источник остановлен"
        if chart_worker:
            chart_worker.shutdown(wait=False, cancel_futures=True)
        for thread in threads:
            if thread:
                thread.join(timeout=6)
        if archive_writer:
            _, finished, writer = archive_writer
            finished.set()
            writer.join(timeout=6)
            if not writer.is_alive():
                self._archive_writer = None
        self._relative_watchlist.close()

    def relative_watchlist(self):
        return self._relative_watchlist.snapshot()

    def candles(self, symbol, interval="1", limit=120):
        interval = str(interval)
        if interval not in INTERVALS:
            raise ValueError("Доступные интервалы свечей: 1, 3, 5, 15, 30, 60 минут")
        limit = self._limit(limit, HISTORY_LIMIT)
        with self._lock:
            candles = self._state(symbol).candles[interval]
            if symbol in LEVEL_SYMBOLS and self._chart_worker:
                self._request_chart_history(symbol, interval, candles)
            return [candles[key][0].public() for key in sorted(candles)[-limit:]]

    def _request_chart_history(self, symbol, interval, candles):
        step = int(interval)*MINUTE_MS
        boundary = _now_ms()//step*step
        if len(candles) >= HISTORY_LIMIT-1 and boundary-step in candles:
            return
        key = symbol, interval
        next_try, pending = self._chart_requests.get(key, (0, None))
        now = time.monotonic()
        if now >= next_try and (pending is None or pending.done()):
            self._chart_requests[key] = (now+10, self._chart_worker.submit(self._load_chart_history, *key))

    def _load_chart_history(self, symbol, interval):
        try:
            self._seed_candles(symbol, interval)
        except (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, InvalidOperation):
            # The next chart poll retries independently of the BTC/ETH market connection.
            pass

    def recent_trades(self, symbol, since_ms=0, limit=120):
        limit = self._limit(limit, TRADE_LIMIT)
        with self._lock:
            trades = [trade for trade in self._state(symbol).trades if trade.time >= since_ms]
            return [trade.public() for trade in sorted(trades, key=lambda trade: trade.time)[-limit:]]

    def order_book(self, symbol, limit=20):
        self._limit(limit, 50)
        with self._lock:
            state = self._state(symbol)
            book = state.book
            now = _now_ms()
            if self._on_demand_depth:
                self._depth_until[symbol] = time.monotonic() + DEPTH_IDLE_SECONDS
                if depth := self._fresh_depth(symbol, now):
                    book = depth
            return {
                "symbol": symbol, "ts": book.exchange_ts, "fresh": self._quote_state(state, now)[-1],
                "depth_pending": self._on_demand_depth and book is state.book,
                "bids": [(float(level), float(size)) for level, size in list(book.bids.items())[:limit]],
                "asks": [(float(level), float(size)) for level, size in list(book.asks.items())[:limit]],
            }

    def _fresh_depth(self, symbol, now):
        book = self._depth_books.get(symbol)
        if (book and book.bids and book.asks and 0 <= now - book.received_at <= MAX_AGE_MS
                and -2_000 <= now - book.exchange_ts <= MAX_AGE_MS):
            return book
        return None

    def quotes(self, symbol, since_ms, until_ms):
        """Return observed executable quotes in an inclusive exchange-time window."""
        with self._lock:
            matches = []
            for quote in reversed(self._state(symbol).quotes):
                if quote.ts < since_ms:
                    break
                if quote.ts <= until_ms:
                    matches.append(quote.public())
            return matches[::-1]

    def archived_candles(self, symbol, interval="1", since_ms=0, until_ms=None, limit=1000):
        """Read archived exchange candles in chronological order, newest page first."""
        self._state(symbol)
        interval = str(interval)
        if interval not in INTERVALS:
            raise ValueError("Доступные интервалы свечей: 1, 3, 5, 15, 30, 60 минут")
        limit = self._limit(limit, 10_000)
        if self._archive is None:
            return []
        until_ms = _now_ms() if until_ms is None else until_ms
        return [candle.public() for candle in self._archive.read_candles(symbol, interval, since_ms, until_ms, limit)]

    def archived_quotes(self, symbol, since_ms=0, until_ms=None, limit=10_000):
        """Read 5s research bars selected by their last observed exchange timestamp."""
        self._state(symbol)
        limit = self._limit(limit, 20_000)
        if self._archive is None:
            return []
        until_ms = _now_ms() if until_ms is None else until_ms
        return self._archive.read_quote_bars(symbol, since_ms, until_ms, limit)

    def snapshot(self, symbol, *, include_windows=False):
        with self._lock:
            now = _now_ms()
            state = self._state(symbol)
            price, bid, ask, spread, latest_ts, latest_market_ts, age, fresh = self._quote_state(state, now)
            bars = state.candles["1"]
            bar = bars[max(bars)][0] if bars else None
            closed = [bars[key][0] for key in sorted(bars) if bars[key][0].confirmed and key + MINUTE_MS <= now]
            depth = self._fresh_depth(symbol, now) if self._on_demand_depth else state.book
            indicators = _indicators(closed, state, now, depth)
            snapshot = {
                "symbol": symbol,
                "ts": latest_ts or None,
                "exchange_ts": latest_market_ts or None,
                "age_ms": age,
                "snapshot_at_ms": now,
                "price": _number(price),
                "bid": _number(bid),
                "ask": _number(ask),
                "spread": _number(spread),
                "spread_bps": _number(spread / ((ask + bid) / 2) * 10_000) if spread is not None else None,
                "open": _number(bar.open) if bar else None,
                "high": _number(bar.high) if bar else None,
                "low": _number(bar.low) if bar else None,
                "volume": _number(bar.volume) if bar else None,
                "fresh": fresh,
                "source": self.source,
                "synthetic": self.source == "replay",
                "indicators": indicators,
            }
            ticker_fresh = (-2_000 <= now - state.ticker_ts <= MAX_AGE_MS
                            and 0 <= now - state.ticker_received_at <= MAX_AGE_MS)
            ticker_fields = {
                "mark_price": "markPrice", "index_price": "indexPrice", "open_interest": "openInterest",
                "open_interest_value": "openInterestValue", "funding_rate": "fundingRate",
                "next_funding_at_ms": "nextFundingTime", "change_24h": "price24hPcnt", "high_24h": "highPrice24h",
                "low_24h": "lowPrice24h", "volume_24h": "volume24h", "turnover_24h": "turnover24h",
            }
            snapshot.update({name: _number(state.ticker.get(key)) if ticker_fresh else None
                             for name, key in ticker_fields.items()})
            if include_windows:
                snapshot["closed_windows"] = self._closed_windows(state, now)
                if ticker_fresh:
                    snapshot["derivatives"] = {key: snapshot[key] for key in
                                               ("mark_price", "index_price", "open_interest", "funding_rate", "next_funding_at_ms")
                                               if snapshot[key] is not None}
                snapshot["range_5m"] = self._prior_range(state, now)
            return snapshot

    def decision_snapshot(self, symbol):
        return self.snapshot(symbol, include_windows=True)

    def strategy_snapshot(self, symbol, window_size):
        snapshot = self.price_action_snapshot(symbol, {"5": window_size})
        snapshot["strategy_bars"] = snapshot.pop("price_action_bars")["5"]
        return snapshot

    def price_action_snapshot(self, symbol, timeframes):
        with self._lock:
            now = _now_ms()
            state = self._state(symbol)
            current, bid, ask, _, received, exchange, age, fresh = self._quote_state(state, now)
            windows = {}
            for interval, length in timeframes.items():
                step = int(interval) * MINUTE_MS
                boundary = now // step * step
                window = (state.candles[interval].get(start) for start in range(boundary - length * step, boundary, step))
                windows[interval] = [item[0].public() for item in window if item and item[0].confirmed]
            return {
                "symbol": symbol, "source": self.source, "fresh": fresh,
                "ts": received, "exchange_ts": exchange, "age_ms": age, "snapshot_at_ms": now,
                "price": _number(current), "bid": _number(bid), "ask": _number(ask),
                "price_action_bars": windows,
            }

    @staticmethod
    def _prior_range(state, at):
        step = 5 * MINUTE_MS
        close_time = at // step * step
        history = [state.candles["5"].get(t) for t in range(close_time - 13 * step, close_time, step)]
        if any(row is None or not row[0].confirmed for row in history):
            return None
        *prior, latest = [row[0] for row in history]
        return {"previous_high": float(max(candle.high for candle in prior)),
                "previous_low": float(min(candle.low for candle in prior)),
                "last_high": float(latest.high), "last_low": float(latest.low),
                "last_close": float(latest.close)}

    @staticmethod
    def _closed_windows(state, at):
        windows = {}
        for interval, bars in state.candles.items():
            duration = int(interval) * MINUTE_MS
            latest = max((start for start, (bar, _) in bars.items()
                          if bar.confirmed and start + duration <= at), default=None)
            if latest is None:
                continue
            bar = bars[latest][0]
            windows[f"{interval}m"] = {
                "close": float(bar.close), "return_pct": float((bar.close / bar.open - 1) * 100),
                "range_bps": float((bar.high - bar.low) / bar.open * 10_000),
                "volume": float(bar.volume),
            }
        return windows

    def health(self):
        now = _now_ms()
        with self._lock:
            markets = {}
            for symbol, state in self._symbols.items():
                age, fresh = self._quote_state(state, now)[-2:]
                markets[symbol] = {"fresh": fresh, "age_ms": age}
            fresh = all(markets[symbol]["fresh"] for symbol in SYMBOLS)
            status, detail = self._status, self._detail
            if status in ("live", "replay") and not fresh:
                status, detail = "stale", "Нет свежей котировки для одного или нескольких инструментов"
            return {
                "source": self.source, "status": status, "detail": detail, "fresh": fresh,
                "symbols": markets, "archive_enabled": self._archive is not None,
                "archive_error": self._archive_error, "history_error": self._history_error,
            }

    def _quote_state(self, state, now):
        price, price_ts, price_received_at = state.price_quote()
        bid, ask = state.book.top()
        latest_ts = max(price_received_at, state.book.received_at)
        old_ts = min(price_ts, price_received_at, state.book.exchange_ts, state.book.received_at)
        age = max(0, now - old_ts) if old_ts else None
        latest_market_ts = max(price_ts, state.book.exchange_ts)
        spread = ask - bid if bid is not None and ask is not None and ask > bid else None
        fresh = bool(
            self._status in ("live", "replay") and price is not None and spread is not None
            and age is not None and age <= MAX_AGE_MS and latest_market_ts <= now + 2_000
        )
        return price, bid, ask, spread, latest_ts, latest_market_ts, age, fresh

    def _restore_archive(self, path):
        try:
            self._archive = MarketArchive(path)
            for symbol, state in self._symbols.items():
                for interval in INTERVALS:
                    for candle in self._archive.read_candles(symbol, interval, 0, _now_ms(), self._history_limits[interval]):
                        state.add_candle(interval, candle, candle.time + int(interval) * MINUTE_MS)
        except (OSError, sqlite3.Error, ValueError, InvalidOperation) as exc:
            self._archive_error = f"Архив не прочитан: {str(exc)[:180]}"
            self._archive = None

    def _archive_write(self, operation, *args):
        if self._archive_writer is None:
            self._perform_archive_write(operation, *args)
            return
        jobs, finished, _ = self._archive_writer
        if not finished.is_set():
            try:
                jobs.put_nowait((operation, args))
            except Full:
                with self._lock:
                    self._archive_error = "Очередь архива Bybit переполнена: часть рыночных данных пропущена"

    def _write_archive(self, jobs, finished):
        drain_until = None
        while True:
            if finished.is_set():
                if drain_until is None:
                    drain_until = time.monotonic() + 2
                if time.monotonic() >= drain_until:
                    if not jobs.empty():
                        with self._lock:
                            self._archive_error = "Архив Bybit остановлен до завершения записи очереди"
                    return
            try:
                operation, args = jobs.get(timeout=.25)
            except Empty:
                if finished.is_set():
                    return
                continue
            self._perform_archive_write(operation, *args)

    def _perform_archive_write(self, operation, *args):
        try:
            operation(*args)
        except (OSError, sqlite3.Error) as exc:
            with self._lock:
                self._archive_error = f"Ошибка записи архива: {str(exc)[:180]}"

    def _archive_quote(self, symbol, quote):
        if not (self._archive and self._archive_quotes):
            return
        bar = self._quote_bars.get(symbol)
        if bar is not None and quote.ts < bar.time + QUOTE_BUCKET_MS:
            bar.add(quote)
            return
        if bar is not None:
            self._archive_write(self._archive.write_quote_bar, symbol, bar)
        self._quote_bars[symbol] = QuoteBar.from_quote(quote)

    def _state(self, symbol):
        if symbol not in self._symbols:
            raise ValueError("Выбери доступный контракт для текущего источника")
        return self._symbols[symbol]

    @staticmethod
    def _limit(limit, maximum):
        if type(limit) is not int or limit < 1 or limit > maximum:
            raise ValueError(f"Лимит должен быть от 1 до {maximum}")
        return limit

    def _set_status(self, status, detail):
        with self._lock:
            if not self._stop.is_set():
                self._status, self._detail = status, detail

    def _active_depth(self, now):
        with self._lock:
            for symbol, until in list(self._depth_until.items()):
                if now >= until:
                    del self._depth_until[symbol]
                    self._depth_books.pop(symbol, None)
            return set(self._depth_until)

    def _run_bybit(self):
        create_connection = self._socket_factory
        transport_error, receive_timeout = OSError, TimeoutError
        if create_connection is None:
            try:
                from websocket import create_connection as websocket_connection
                from websocket import WebSocketException, WebSocketTimeoutException
            except ImportError:
                self._set_status("error", "Для Bybit в браузерном режиме установите пакет websocket-client")
                return
            # recv() decodes text as UTF-8. Skip the library's additional byte-by-byte check.
            create_connection = partial(websocket_connection, skip_utf8_validation=True)
            transport_error, receive_timeout = WebSocketException, WebSocketTimeoutException

        delay = 1
        while not self._stop.is_set():
            connection = None
            connected_since = None
            try:
                with self._lock:
                    for state in self._symbols.values():
                        state.reset_streams()
                    self._depth_books.clear()
                connection = create_connection(BYBIT_WS, timeout=5, suppress_origin=True)
                connection.settimeout(1)
                topics = [f"{topic}.{symbol}" for symbol in self._symbols
                          for topic in ("publicTrade", "tickers", *(f"kline.{i}" for i in INTERVALS))]
                topics.extend(f"orderbook.{1 if self._on_demand_depth else 50}.{symbol}"
                              for symbol in self._symbols)
                connection.send(json.dumps({"op": "subscribe", "args": topics}))
                tape_topics = [f"orderbook.1.{symbol}" for symbol in LEVEL_SYMBOLS]
                # REST history can be slow or unavailable while live quotes are already flowing.
                self._backfill_requested.set()
                last_data = connected_since = time.monotonic()
                next_ping = last_data + 15
                next_health_check = last_data + 30
                next_depth_check = last_data
                level_subscribed = False
                active_depth = set()
                while not self._stop.is_set():
                    if not self._on_demand_depth and level_subscribed != self.level_tape.enabled:
                        level_subscribed = self.level_tape.enabled
                        connection.send(json.dumps({"op": "subscribe" if level_subscribed else "unsubscribe",
                                                    "args": tape_topics}))
                    now = time.monotonic()
                    if self._on_demand_depth and now >= next_depth_check:
                        wanted = self._active_depth(now)
                        for op, symbols in (("unsubscribe", active_depth - wanted), ("subscribe", wanted - active_depth)):
                            if symbols:
                                connection.send(json.dumps({"op": op,
                                                            "args": [f"orderbook.50.{symbol}" for symbol in sorted(symbols)]}))
                        active_depth = wanted
                        next_depth_check = now + 0.5
                    if now - last_data >= 30:
                        raise TimeoutError("Публичный поток Bybit перестал передавать рыночные данные")
                    if now >= next_ping:
                        connection.send('{"op":"ping"}')
                        next_ping = now + 15
                    if now >= next_health_check:
                        if not self.health()["fresh"]:
                            raise TimeoutError("Нет свежих котировок по всем инструментам")
                        next_health_check = now + 10
                    try:
                        frame = connection.recv()
                    except receive_timeout:
                        continue
                    if not frame:
                        raise ConnectionError("Публичный поток Bybit отключён")
                    payload = json.loads(frame)
                    if payload.get("op") == "subscribe" and payload.get("success") is False:
                        raise ConnectionError("Bybit отклонил подписку на рыночный поток")
                    if payload.get("topic"):
                        self._apply_bybit(payload, _now_ms())
                        last_data = time.monotonic()
                        if self._status != "live":
                            self._set_status("live", "Публичный поток Bybit V5")
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                    InvalidOperation, transport_error) as exc:
                detail = f"Переподключение Bybit: {str(exc)[:180]}"
                self._set_status("reconnecting", detail)
                if connected_since is not None and not self._stop.is_set():
                    LOGGER.warning("%s", detail)
            finally:
                self.level_tape.reset_streams()
                if connection is not None:
                    try:
                        connection.close(timeout=0)
                    except (OSError, transport_error):
                        pass
            if connected_since and time.monotonic() - connected_since >= 30:
                delay = 1
            if self._stop.wait(delay):
                break
            delay = min(30, delay * 2)
        if self._archive and self._archive_quotes:
            for symbol, bar in self._quote_bars.items():
                self._archive_write(self._archive.write_quote_bar, symbol, bar)
            self._quote_bars.clear()

    def _backfill_bybit(self):
        while not self._stop.is_set():
            self._backfill_requested.wait()
            self._backfill_requested.clear()
            if self._stop.is_set():
                return
            try:
                if not self._seed_bybit():
                    return
            except (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, InvalidOperation) as exc:
                with self._lock:
                    self._history_error = f"История Bybit: {str(exc)[:160]}"
                if not self._stop.wait(10):
                    self._backfill_requested.set()
            else:
                with self._lock:
                    self._history_error = None

    def _seed_bybit(self):
        for symbol in SYMBOLS:
            for interval in INTERVALS:
                if self._stop.is_set():
                    return False
                self._seed_candles(symbol, interval)
        return True

    def _seed_candles(self, symbol, interval):
        query = urlencode({"category": "linear", "symbol": symbol, "interval": interval,
                           "limit": self._history_limits[interval]})
        request = Request(f"{BYBIT_REST}?{query}", headers={"Accept": "application/json"})
        with urlopen(request, timeout=5) as response:
            payload = json.loads(response.read(2_000_000))
        if payload.get("retCode") != 0:
            raise ConnectionError(f"Публичный API Bybit вернул ошибку {payload.get('retCode')}")
        exchange_ts = int(payload.get("time", _now_ms()))
        result = payload["result"]
        if result.get("symbol") != symbol or result.get("category") != "linear":
            raise ValueError("Bybit вернул свечи другого инструмента")
        candles = [Candle.parse(*row[:6], int(row[0]) + int(interval)*MINUTE_MS <= exchange_ts, interval)
                   for row in result["list"]]
        with self._lock:
            if self._stop.is_set():
                return
            state = self._state(symbol)
            for candle in candles:
                state.add_candle(interval, candle, exchange_ts)
        if self._archive:
            self._archive_write(self._archive.write_candles, symbol, interval, candles)

    def _apply_bybit(self, payload, received_at):
        parts = payload["topic"].split(".")
        message, symbol = parts[0], parts[-1]
        alt = symbol in LEVEL_SYMBOLS
        if alt and message in ("orderbook", "publicTrade", "tickers"):
            if message != "orderbook" or parts[1] == "1":
                self.level_tape.ingest(payload, received_at)
        shallow = self._on_demand_depth
        if message == "orderbook" and parts[1] == "1" and not shallow:
            return
        data = payload["data"]
        exchange_ts = int(payload["ts"])
        if exchange_ts <= 0:
            raise ValueError("Некорректная метка времени Bybit")
        quote = None
        closed = []
        with self._lock:
            state = self._state(symbol)
            if message == "orderbook" and data["s"] == symbol:
                depth = parts[1]
                match_ts = int(payload.get("cts", exchange_ts))
                if match_ts <= 0:
                    raise ValueError("Некорректная метка времени стакана Bybit")
                if shallow and depth == "50":
                    if symbol in self._depth_until:
                        book = self._depth_books.get(symbol)
                        if book is None:
                            book = self._depth_books[symbol] = OrderBook()
                        book.apply(data, payload["type"], match_ts, received_at)
                elif depth == ("1" if shallow else "50") and state.book.apply(data, payload["type"], match_ts, received_at):
                    quote = state.record_quote()
            elif message == "tickers" and data.get("symbol", symbol) == symbol:
                state.apply_ticker(data, payload["type"], int(payload["cs"]), exchange_ts, received_at)
            elif message == "publicTrade":
                trades = [self._parse_trade(row, received_at) for row in data if row["s"] == symbol]
                for trade in trades:
                    state.add_trade(trade)
            elif message == "kline" and parts[1] in INTERVALS:
                interval = parts[1]
                candles = [Candle.parse(row["start"], row["open"], row["high"], row["low"], row["close"],
                                        row["volume"], row["confirm"], interval)
                           for row in data if str(row["interval"]) == interval]
                for candle in candles:
                    if state.add_candle(interval, candle, exchange_ts) and candle.confirmed:
                        closed.append(candle)
        if self._archive and closed:
            self._archive_write(self._archive.write_candles, symbol, interval, closed)
        if quote:
            self._archive_quote(symbol, quote)

    @staticmethod
    def _parse_trade(row, received_at):
        timestamp = int(row["T"])
        if not isinstance(row["i"], str) or not row["i"] or timestamp <= 0 or row["S"] not in ("Buy", "Sell"):
            raise ValueError("Некорректная публичная сделка Bybit")
        return Trade(row["i"], timestamp, received_at, _decimal(row["p"]), _decimal(row["v"]), row["S"])

    def _run_replay(self):
        origin = _now_ms() // MINUTE_MS * MINUTE_MS
        extended = max((self._history_limits[i]*int(i) for i in INTERVALS
                        if self._history_limits[i] > HISTORY_LIMIT), default=0)
        start = -(max(HISTORY_LIMIT * 15, extended) + 60)
        history = {symbol: deque(
            (_replay_candle(symbol, origin, minute, 60) for minute in range(start, 0)),
            maxlen=-start + 60,
        ) for symbol in SYMBOLS}
        with self._lock:
            self._symbols = {symbol: SymbolMarket(history_limits=self._history_limits) for symbol in SYMBOLS}
            for symbol in SYMBOLS:
                bars = list(history[symbol])
                for interval in INTERVALS:
                    period = int(interval)
                    aligned = [bar for bar in bars if (bar.time // MINUTE_MS) % period == 0]
                    by_time = {bar.time: index for index, bar in enumerate(bars)}
                    for first in aligned[-self._history_limits[interval]:]:
                        index = by_time[first.time]
                        group = bars[index:index + period]
                        if len(group) == period:
                            self._symbols[symbol].add_candle(interval, _aggregate(group, True), origin)
        self._set_status("replay", "Синтетические котировки для проверки терминала")
        minute = 0
        last_tick = -1
        while not self._stop.is_set():
            now = _now_ms()
            elapsed = max(0, (now - origin) // 1_000)
            if elapsed > last_tick:
                current_minute, seconds = divmod(elapsed, 60)
                with self._lock:
                    for symbol in SYMBOLS:
                        state = self._symbols[symbol]
                        for finished in range(max(minute, current_minute + start), current_minute):
                            history[symbol].append(_replay_candle(symbol, origin, finished, 60))
                            self._replay_candles(state, history[symbol], None, now)
                        current = _replay_candle(symbol, origin, current_minute, seconds)
                        self._replay_candles(state, history[symbol], current, now)
                        self._replay_quote(symbol, state, elapsed, current.close, now)
                minute = current_minute
                last_tick = elapsed
            self._stop.wait(0.25)

    @staticmethod
    def _replay_candles(state, history, current, now):
        last = current or history[-1]
        minute = last.time // MINUTE_MS
        for interval in INTERVALS:
            period = int(interval)
            count = minute % period + 1
            candles = [current] if current else []
            candles.extend(history[-offset] for offset in range(1, count + 1 - len(candles)))
            candles.reverse()
            state.add_candle(interval, _aggregate(candles, current is None and count == period), now)

    @staticmethod
    def _replay_quote(symbol, state, elapsed, price, now):
        previous_price, _, _ = state.price_quote()
        price_tick = Decimal("0.10") if symbol == "BTCUSDT" else Decimal("0.01")
        bids = {price - price_tick * level: Decimal(5 + (elapsed + level) % 9) / 10
                for level in range(1, 6)}
        asks = {price + price_tick * level: Decimal(5 + (elapsed - level) % 9) / 10
                for level in range(1, 6)}
        state.book = OrderBook(bids, asks, elapsed + 1, now, now)
        state.ticker = {"lastPrice": price, "markPrice": price, "indexPrice": price}
        state.ticker_ts = state.ticker_received_at = now
        side = "Buy" if previous_price is None or price >= previous_price else "Sell"
        quantity = Decimal(1 + elapsed % 13) / 1000
        state.add_trade(Trade(f"replay-{symbol}-{now}", now, now, price, quantity, side))
        state.record_quote()


def _replay_price(symbol, elapsed):
    base, phase = (67_410, 0.8) if symbol == "BTCUSDT" else (3_480, 1.9)
    movement = (
        0.006 * math.sin(elapsed / 1960 + phase)
        + 0.003 * math.sin(elapsed / 390 + phase)
        + 0.0012 * math.sin(elapsed / 103 + phase)
        + 0.00045 * math.sin(elapsed / 21 + phase)
        + 0.00016 * math.sin(elapsed / 5.1 + phase)
    )
    precision = 1 if symbol == "BTCUSDT" else 2
    return Decimal(f"{base * (1 + movement):.{precision}f}")


def _replay_candle(symbol, origin, minute, seconds):
    start_seconds = minute * 60
    prices = [_replay_price(symbol, start_seconds + offset) for offset in range(0, seconds + 1, 5)]
    close = _replay_price(symbol, start_seconds + seconds)
    prices.append(close)
    regular_volume = Decimal(8 + (minute * 7 + (10 if symbol == "ETHUSDT" else 0)) % 24)
    return Candle(origin + minute * MINUTE_MS, prices[0], max(prices), min(prices), close,
                  regular_volume * seconds / 60, seconds == 60)


def _aggregate(candles, confirmed):
    return Candle(candles[0].time, candles[0].open, max(candle.high for candle in candles),
                  min(candle.low for candle in candles), candles[-1].close,
                  sum((candle.volume for candle in candles), ZERO), confirmed)
