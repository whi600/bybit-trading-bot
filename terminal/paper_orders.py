"""Persistent manual paper orders using the engine's market and trade journal."""

from decimal import Decimal
from hashlib import sha256
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from .capital import MAX_LEVERAGE, order_capital
from .engine import MAX_QUOTE_AGE_MS, as_json_number, encode, number, price, record
from .market import market_symbols

INITIAL_BALANCE = Decimal("10000")
ORDER_TYPES = ("MARKET", "LIMIT", "CONDITIONAL")
TRIGGERS = {"LAST": "price", "MARK": "mark_price", "INDEX": "index_price"}
OPEN_ORDERS = ("NEW", "TRIGGERED")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,80}\Z")
DEPTH_PENDING = "Полный стакан Bybit загружается. Повтори действие после обновления."

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_orders (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, symbol TEXT NOT NULL,
    action TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_orders_recent ON paper_orders(source, created_at DESC);
CREATE INDEX IF NOT EXISTS paper_orders_pending ON paper_orders(source, created_at)
    WHERE status IN ('NEW','TRIGGERED');
"""


def _optional_price(value):
    return None if value is None or value == "" else price(value)


def _validate_exits(action, reference, stop, target):
    long = action == "LONG"
    if stop is not None and (stop >= reference if long else stop <= reference):
        raise ValueError("Стоп должен быть со стороны убытка относительно проверяемой цены")
    if target is not None and (target <= reference if long else target >= reference):
        raise ValueError("Цель должна быть со стороны прибыли относительно проверяемой цены")


def _ratio_levels(action, entry, multiple, risk_percent):
    distance = entry * risk_percent / 100
    side = 1 if action == "LONG" else -1
    stop, target = entry - side * distance, entry + side * distance * multiple
    if stop <= 0 or target <= 0:
        raise ValueError("Уменьши расстояние до стопа, чтобы обе цены были положительными")
    return stop, target


def _book_average(levels, size, side, limit=None):
    value, remaining = Decimal(0), size
    for level, volume in levels:
        level = price(level)
        if limit is not None and side * (level - limit) > 0:
            break
        amount = min(remaining, price(volume))
        value += level * amount
        remaining -= amount
        if remaining == 0:
            return value / size
    return None


def _book_fresh(book, now):
    return (not book.get("depth_pending") and book["fresh"] and -2000 <= now - book["ts"] <= MAX_QUOTE_AGE_MS
            and bool(book["bids"] and book["asks"]))


class PaperOrders:
    def __init__(self, engine):
        self.engine = engine
        self.db = engine._db
        self.source = engine._source
        self.session_id = f"manual:{self.source}"
        self.db.executescript(SCHEMA)

    def orders(self, limit=150):
        with self.engine._lock:
            return [record(row) for row in self.db.execute(
                "SELECT * FROM paper_orders WHERE source=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (self.source, limit),
            )]

    def _pending(self):
        return [record(row) for row in self.db.execute(
            "SELECT * FROM paper_orders WHERE source=? AND status IN ('NEW','TRIGGERED') ORDER BY created_at, rowid",
            (self.source,),
        )]

    def open_orders(self):
        with self.engine._lock:
            return list(reversed(self._pending()))

    def _funds(self, exclude_order=None):
        balance = self.initial_balance
        occupied = Decimal(0)
        closing_fees = Decimal(0)
        for row in self.db.execute("SELECT * FROM trades WHERE rowid>? OR status='OPEN'", (self.engine.capital_after_trade,)):
            trade = record(row)
            if trade["source"] != self.source:
                continue
            if trade["status"] == "OPEN":
                balance -= Decimal(str(trade["fees"]))
                occupied += Decimal(str(trade["margin"]))
                closing_fees += Decimal(str(trade.get("close_fee_reserve", 0)))
            elif trade.get("pnl_net") is not None:
                balance += Decimal(str(trade["pnl_net"]))
        reserved = sum((Decimal(str(order["reserve_usdt"])) for order in self._pending()
                        if order["id"] != exclude_order), Decimal(0))
        reserved += sum((Decimal(str(row["amount"])) for row in self.db.execute(
            "SELECT id, json_extract(details,'$.reserved_usdt') AS amount FROM signals "
            "WHERE status='ACTIVE' AND expires_at>? AND json_extract(details,'$.limit_state')='RESTING'",
            (self.engine._clock(),),
        ) if row["id"] != exclude_order), Decimal(0))
        return balance, occupied, reserved + closing_fees

    @property
    def initial_balance(self):
        return self.engine.capital.balance if self.engine.capital else INITIAL_BALANCE

    def available(self, exclude_order=None):
        balance, occupied, reserved = self._funds(exclude_order)
        return balance - occupied - reserved

    def wallet(self):
        with self.engine._lock:
            balance, occupied, reserved = self._funds()
            return {"initial": float(self.initial_balance), "balance": float(balance), "margin": float(occupied),
                    "reserved": float(reserved), "available": float(balance - occupied - reserved)}

    def _capital_required(self, notional, leverage, action="SHORT"):
        fee = self.engine.risk.fee_rate
        if self.engine.capital is None:
            return notional / leverage + notional * fee
        return order_capital(notional, leverage, fee, 1 if action == "LONG" else -1)

    def _check_funds(self, needed, skip_order=None):
        if needed > self.available(skip_order):
            raise ValueError("Недостаточно свободных виртуальных USDT")

    def _position_exists(self, symbol):
        return self.db.execute("SELECT 1 FROM trades WHERE symbol=? AND status='OPEN'", (symbol,)).fetchone()

    def place(self, symbol, action, kind, size, leverage, *, size_mode="USDT",
              limit_price=None, trigger_price=None, trigger_by="LAST", stop_loss=None, take_profit=None,
              reward_multiple=None, risk_percent=None, request_id=None):
        if symbol not in market_symbols(self.source) or action not in ("LONG", "SHORT") or kind not in ORDER_TYPES:
            raise ValueError("Проверьте контракт, сторону и тип ордера")
        if type(leverage) is not int or not 1 <= leverage <= MAX_LEVERAGE:
            raise ValueError(f"Доступно расчётное плечо от 1× до {MAX_LEVERAGE}×")
        if size_mode not in ("USDT", "COIN"):
            raise ValueError("Укажите сумму в USDT или количество монет")
        size = price(size)
        limit = _optional_price(limit_price) if kind != "MARKET" else None
        trigger = _optional_price(trigger_price) if kind == "CONDITIONAL" else None
        stop, target = _optional_price(stop_loss), _optional_price(take_profit)
        percent = None
        if reward_multiple is not None or risk_percent is not None:
            if type(reward_multiple) is not int or reward_multiple not in (3, 4) or stop is not None or target is not None:
                raise ValueError("Выбери пропорцию 3:1 или 4:1 и расстояние до стопа в процентах")
            percent = number(risk_percent)
            if percent <= 0:
                raise ValueError("Расстояние до стопа должно быть больше нуля")
        if kind == "LIMIT" and limit is None:
            raise ValueError("Введите лимитную цену")
        if kind == "CONDITIONAL" and (trigger is None or trigger_by not in TRIGGERS):
            raise ValueError("Введите цену и источник срабатывания")
        order_id, request_hash = str(uuid4()), None
        if request_id is not None:
            if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
                raise ValueError("Некорректный идентификатор заявки")
            order_id = str(uuid5(NAMESPACE_URL, f"paper-request:{self.source}:{request_id}"))
            request_hash = sha256(encode({
                "symbol": symbol, "action": action, "kind": kind, "size": str(size), "size_mode": size_mode,
                "limit": str(limit), "trigger": str(trigger), "trigger_by": trigger_by, "stop": str(stop),
                "target": str(target), "multiple": reward_multiple, "percent": str(percent),
            }).encode()).hexdigest()
        with self.engine._lock, self.db:
            if request_hash and (existing := self.db.execute("SELECT * FROM paper_orders WHERE id=?", (order_id,)).fetchone()):
                existing = record(existing)
                if existing.get("request_hash") != request_hash:
                    raise ValueError("Этот идентификатор уже использован для другой заявки")
                return existing
            if self.engine._level_order_active():
                raise ValueError("Дождитесь закрытия позиции или заявки стратегии «Удержание уровня»")
            now = self.engine._clock()
            quote = self.engine._snapshot(symbol)
            if not self.engine._fresh_snapshot(quote, now):
                raise ValueError("Дождитесь свежей котировки")
            if self._position_exists(symbol):
                raise ValueError("По этому контракту уже открыта виртуальная позиция")
            book = self.engine.market.order_book(symbol, limit=50) if kind == "MARKET" else None
            if book and book.get("depth_pending"):
                raise ValueError(DEPTH_PENDING)
            bid, ask, _ = self.engine._quote_values(quote)
            spot = ask if action == "LONG" else bid
            reference = limit or trigger or spot
            if percent is not None:
                stop, target = _ratio_levels(action, reference, reward_multiple, percent)
            _validate_exits(action, reference, stop, target)
            quantity = size / reference if size_mode == "USDT" else size
            lot = self.engine.instrument_lot(symbol)
            if lot is not None:
                if size_mode == "USDT":
                    quantity = lot.bound(quantity, reference, leverage)
                lot.validate(quantity, reference, leverage)
            if as_json_number(quantity) <= 0:
                raise ValueError("Количество слишком мало для симулятора")
            reserve = self._capital_required(quantity * reference, leverage, action)
            self._check_funds(reserve)
            current = price(quote.get(TRIGGERS[trigger_by])) if trigger is not None else None
            details = {
                "quantity": as_json_number(quantity), "leverage": leverage, "limit_price": as_json_number(limit) if limit else None,
                "trigger_price": as_json_number(trigger) if trigger else None, "trigger_by": trigger_by if trigger else None,
                "rising": trigger >= current if trigger is not None else None, "triggered_at": None,
                "stop_loss": as_json_number(stop) if stop else None, "take_profit": as_json_number(target) if target else None,
                "reserve_usdt": as_json_number(reserve), "trade_id": None, "fill_price": None, "reason": None,
            }
            if percent is not None:
                details.update(reward_multiple=reward_multiple, risk_percent=str(percent))
            if request_hash:
                details["request_hash"] = request_hash
            self.db.execute(
                "INSERT OR IGNORE INTO sessions(id,status,started_at,ends_at,source) VALUES (?,'MANUAL',?,?,?)",
                (self.session_id, now, now, self.source),
            )
            self.db.execute(
                "INSERT INTO paper_orders VALUES (?,?,?,?,?,'NEW',?,?,?)",
                (order_id, self.source, symbol, action, kind, now, now, encode(details)),
            )
            self._advance(self._fetch(order_id), now, quote, book=book)
            order = self._fetch(order_id)
            if kind == "MARKET" and order["status"] == "NEW":
                self._change(order, "REJECTED", now, reason="Недостаточно видимой ликвидности для полного исполнения")
                order = self._fetch(order_id)
            return order

    def _fetch(self, order_id):
        row = self.db.execute("SELECT * FROM paper_orders WHERE source=? AND id=?", (self.source, order_id)).fetchone()
        if row is None:
            raise ValueError("Виртуальный ордер не найден")
        return record(row)

    def _change(self, order, status, now, **updates):
        details = {key: value for key, value in order.items()
                   if key not in ("id", "source", "symbol", "action", "kind", "status", "created_at", "updated_at")}
        self.db.execute("UPDATE paper_orders SET status=?, updated_at=?, details=? WHERE id=?",
                        (status, now, encode({**details, **updates}), order["id"]))
        order.update(status=status, updated_at=now, **updates)

    def cancel(self, order_id):
        with self.engine._lock, self.db:
            order = self._fetch(order_id)
            if order["status"] not in OPEN_ORDERS:
                raise ValueError("Ордер уже исполнен, отменён или отклонён")
            self._change(order, "CANCELLED", self.engine._clock())
            return order

    def advance(self, now):
        for order in self._pending():
            if not self._position_exists(order["symbol"]):
                self._advance(order, now, self.engine._snapshot(order["symbol"]))

    def _advance(self, order, now, quote, *, book=None):
        if not self.engine._fresh_snapshot(quote, now):
            return
        if order["kind"] == "CONDITIONAL" and order["triggered_at"] is None:
            value = quote.get(TRIGGERS[order["trigger_by"]])
            if value is None:
                return
            reached = value >= order["trigger_price"] if order["rising"] else value <= order["trigger_price"]
            if not reached:
                return
            self._change(order, "TRIGGERED", now, triggered_at=now)
        try:
            execution = self._execution(order, now, quote, book=book)
            if execution is None:
                return
            entry, book_quote = execution
            size = price(order["quantity"])
            lot = self.engine.instrument_lot(order["symbol"])
            if lot is not None:
                lot.validate(size, entry, order["leverage"])
            self._check_funds(self._capital_required(entry * size, order["leverage"], order["action"]), order["id"])
            bid, ask, _ = self.engine._quote_values(book_quote)
            exit_reference = bid if order["action"] == "LONG" else ask
            stop, target = _optional_price(order["stop_loss"]), _optional_price(order["take_profit"])
            if order.get("reward_multiple") is not None:
                stop, target = _ratio_levels(order["action"], entry, order["reward_multiple"],
                                             number(order["risk_percent"]))
            _validate_exits(order["action"], entry, stop, target)
            _validate_exits(order["action"], exit_reference, stop, target)
        except ValueError as exc:
            self._change(order, "REJECTED", now, reason=str(exc))
            return
        trade_id = str(uuid5(NAMESPACE_URL, f"paper-order:{order['id']}"))
        levels = {"stop_loss": as_json_number(stop) if stop else None,
                  "take_profit": as_json_number(target) if target else None}
        self.engine._open_trade(trade_id, self.session_id, order["symbol"], order["action"], now, entry, size,
                                order["leverage"], levels["stop_loss"], levels["take_profit"], book_quote,
                                order_id=order["id"])
        self._change(order, "FILLED", now, trade_id=trade_id, fill_price=as_json_number(entry), **levels)
        active = self.engine._active_session()
        if active:
            self.engine._cancel_active_signals(active["id"], now)
        self.engine._log("INFO", f"Исполнен виртуальный ордер {order['symbol']}", self.session_id)

    def _execution(self, order, now, quote, *, book=None):
        if book is None:
            book = self.engine.market.order_book(order["symbol"], limit=50)
        if not _book_fresh(book, now):
            return None
        quote = {**quote, "bid": book["bids"][0][0], "ask": book["asks"][0][0]}
        side = 1 if order["action"] == "LONG" else -1
        size = price(order["quantity"])
        limit = _optional_price(order["limit_price"])
        if limit is None:
            self.engine._quote_cost_rate(*self.engine._quote_values(quote))
        average = _book_average(book["asks" if side > 0 else "bids"], size, side, limit)
        if average is None:
            return None
        entry = average * (1 + side * self.engine.risk.slippage_rate) if limit is None else average
        return entry, quote

    def market_exit(self, trade, now, quote):
        book = self.engine.market.order_book(trade["symbol"], limit=50)
        if book.get("depth_pending"):
            raise ValueError(DEPTH_PENDING)
        if not _book_fresh(book, now):
            raise ValueError("Для закрытия нужен свежий стакан")
        if (pending := trade.get("pending_market_exit")) and book["ts"] < pending["at"]:
            raise ValueError("Ждём обновления стакана после срабатывания выхода")
        side = -1 if trade["action"] == "LONG" else 1
        average = _book_average(book["bids" if side < 0 else "asks"], price(trade["quantity"]), side)
        if average is None:
            raise ValueError("В стакане недостаточно объёма для полного закрытия")
        return average, {**quote, "book_ts": book["ts"], "bid": book["bids"][0][0], "ask": book["asks"][0][0]}

    def update_exits(self, trade_id, stop_loss=None, take_profit=None):
        stop, target = _optional_price(stop_loss), _optional_price(take_profit)
        with self.engine._lock, self.db:
            now = self.engine._clock()
            self.engine._update_trades(now)
            trade = self.engine._trade(trade_id)
            if trade["status"] != "OPEN" or trade["source"] != self.source:
                raise ValueError("Позиция уже закрыта")
            if trade.get("execution_profile") == "sercrypto":
                raise ValueError("Стоп и цель SerCrypto заданы правилами стратегии")
            quote = self.engine._snapshot(trade["symbol"])
            if not self.engine._fresh_snapshot(quote, now):
                raise ValueError("Для изменения стопа и цели нужна свежая котировка")
            bid, ask, _ = self.engine._quote_values(quote)
            _validate_exits(trade["action"], bid if trade["action"] == "LONG" else ask, stop, target)
            details = self.engine._trade_details(trade)
            details.update(stop_loss=as_json_number(stop) if stop else None, take_profit=as_json_number(target) if target else None)
            details["last_quote_at"] = now
            details["last_quote_received_at"] = now - 1
            self.db.execute("UPDATE trades SET details=? WHERE id=?", (encode(details), trade_id))
            return self.engine._trade(trade_id)
