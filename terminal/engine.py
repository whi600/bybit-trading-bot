"""Persistent session scheduler, signal validation and local paper execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from math import ceil
from pathlib import Path
import json
import sqlite3
import threading
from time import time_ns
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid4, uuid5

from . import forecast, level_hold
from .capital import CapitalSettings, bankruptcy_price, close_fee_reserve, liquidation_level, order_capital
from .experience import Experience, FACTORS
from .market import market_symbols
from .protection import load_profiles, observe as observe_protection, settings as protection_settings
from .sercrypto_core import ENTRY_WINDOW_MS
from .trade_review import observe_exit_net, review_trade
from .trade_ticket import copy_values

SYMBOLS = ("BTCUSDT", "ETHUSDT")
SESSION_SECONDS = 90 * 60
CYCLE_SECONDS = 120
ANALYSIS_TARGET_SECONDS = 60
ANALYSIS_DEADLINE_SECONDS = 110
LEVERAGE = 5
MAX_QUOTE_AGE_MS = 10_000
TIMED_EXIT_TOLERANCE_MS = 5_000
ENTRY_BAND = Decimal("0.0008")
STOP_DISTANCE = Decimal("0.0035")
MAX_ENTRY_DRIFT = STOP_DISTANCE / 2
EMA_CHART_PROFILE = "ema-chart"
EMA_CHART_RISK_USDT = Decimal("0.50")
SERCRYPTO_PROFILE = "sercrypto"
TIMED_PROFILES = (level_hold.PROFILE, SERCRYPTO_PROFILE)
MAX_HOLD_SECONDS = level_hold.LevelHoldStrategy.holding_seconds
# Legacy limit approvals kept their last queue state even after expiry or cancellation.
SIGNAL_CONFIRMED = """(status='CONFIRMED' OR json_extract(details,'$.confirmed_at') IS NOT NULL
                       OR json_extract(details,'$.limit_state') IN ('QUEUED','RESTING'))"""

TRADE_TABLE = """
CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY, signal_id TEXT UNIQUE REFERENCES signals(id),
    session_id TEXT NOT NULL REFERENCES sessions(id), symbol TEXT NOT NULL,
    action TEXT NOT NULL, status TEXT NOT NULL, opened_at INTEGER NOT NULL,
    deadline_at INTEGER, closed_at INTEGER, details TEXT NOT NULL
);
"""
TRADE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS trades_recent ON trades(session_id, opened_at DESC)",
    "CREATE INDEX IF NOT EXISTS trades_latest ON trades(opened_at DESC)",
    "CREATE INDEX IF NOT EXISTS trades_closed ON trades(closed_at) WHERE status='CLOSED'",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_open_trade_per_symbol ON trades(symbol) WHERE status = 'OPEN'",
)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, started_at INTEGER NOT NULL,
    ends_at INTEGER NOT NULL, ended_at INTEGER, next_cycle_at INTEGER,
    cycle_count INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_session ON sessions ((1))
    WHERE status IN ('RUNNING','PAUSED');
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    symbol TEXT NOT NULL, cycle_no INTEGER NOT NULL, action TEXT NOT NULL,
    status TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER,
    details TEXT NOT NULL, UNIQUE(session_id, cycle_no, symbol)
);
CREATE INDEX IF NOT EXISTS signals_recent ON signals(session_id, symbol, created_at DESC);
CREATE INDEX IF NOT EXISTS signals_latest ON signals(created_at DESC);
CREATE INDEX IF NOT EXISTS signals_active_expiry ON signals(expires_at) WHERE status='ACTIVE';
{TRADE_TABLE}
{';'.join(TRADE_INDEXES)};
CREATE TABLE IF NOT EXISTS closed_trade_events (
    id INTEGER PRIMARY KEY, trade_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, level TEXT NOT NULL,
    message TEXT NOT NULL, session_id TEXT REFERENCES sessions(id)
);
CREATE TABLE IF NOT EXISTS paper_capital (
    id INTEGER PRIMARY KEY CHECK (id=1), balance TEXT NOT NULL, leverage INTEGER NOT NULL,
    after_trade INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS assistant_preferences (
    id INTEGER PRIMARY KEY CHECK (id=1), strategy TEXT NOT NULL
);
""" + forecast.SCHEMA


def now_ms() -> int:
    return time_ns() // 1_000_000


def number(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("Ожидалось число")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Ожидалось число") from exc
    if not result.is_finite() or abs(result) > Decimal("1000000000000"):
        raise ValueError("Число вне допустимого диапазона")
    return result


def price(value: Any) -> Decimal:
    result = number(value)
    if result <= 0:
        raise ValueError("Цена должна быть положительной")
    return result


def bounded_text(value: Any, limit: int) -> str:
    return value.strip()[:limit].encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else ""


def encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def record(row: sqlite3.Row) -> dict:
    result = dict(row)
    if "details" in result:
        result.update(json.loads(result.pop("details")))
    return result


def as_json_number(value: Decimal) -> float:
    return float(round(value, 12))


@dataclass(frozen=True)
class RiskSettings:
    signal_ttl_seconds: int = 45
    quote_notional: Decimal = Decimal("1000")
    fee_bps: Decimal = Decimal("5.5")
    slippage_bps: Decimal = Decimal("1")
    max_spread_bps: Decimal = Decimal("12")
    min_net_reward_risk: Decimal = Decimal("3")
    max_trade_loss: Decimal = Decimal("20")
    max_session_loss: Decimal = Decimal("50")
    max_daily_loss: Decimal = Decimal("100")
    max_consecutive_losses: int = 3
    min_target_usdt: Decimal = Decimal("0")
    min_target_cost_multiple: Decimal = Decimal("0")
    cooldown_seconds: int = 0
    max_equity_drawdown: Decimal = Decimal("0")

    def __post_init__(self):
        if type(self.signal_ttl_seconds) is not int or not 1 <= self.signal_ttl_seconds <= 60:
            raise ValueError("Срок действия сигнала должен составлять от 1 до 60 секунд")
        if type(self.max_consecutive_losses) is not int or self.max_consecutive_losses < 1:
            raise ValueError("Требуется положительный лимит серии убытков")
        if type(self.cooldown_seconds) is not int or not 0 <= self.cooldown_seconds <= 3600:
            raise ValueError("Пауза между сделками должна составлять от 0 до 3600 секунд")
        for field in ("quote_notional", "max_spread_bps", "min_net_reward_risk",
                      "max_trade_loss", "max_session_loss", "max_daily_loss"):
            object.__setattr__(self, field, price(getattr(self, field)))
        for field in ("fee_bps", "slippage_bps"):
            value = number(getattr(self, field))
            if not 0 <= value < 10_000:
                raise ValueError("Недопустимый размер издержек")
            object.__setattr__(self, field, value)
        for field in ("min_target_usdt", "min_target_cost_multiple", "max_equity_drawdown"):
            value = number(getattr(self, field))
            if value < 0:
                raise ValueError("Минимальная цель и запас к издержкам не могут быть отрицательными")
            object.__setattr__(self, field, value)

    @property
    def fee_rate(self) -> Decimal:
        return self.fee_bps / 10_000

    @property
    def slippage_rate(self) -> Decimal:
        return self.slippage_bps / 10_000


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    entry_low: Decimal | str | int | float | None = None
    entry_high: Decimal | str | int | float | None = None
    stop_loss: Decimal | str | int | float | None = None
    take_profit: Decimal | str | int | float | None = None
    invalidation: str = ""
    evidence: tuple[str, ...] = ()
    model_version: str = ""
    knowledge_version: str = ""
    prompt_version: int | None = None
    probability_up: float | None = None
    probability_down: float | None = None
    expected_return_bps: float | None = None
    evidence_valid: bool = True
    verified_facts: tuple[dict, ...] = ()
    facts_valid: bool = True
    setup_key: str = ""
    invalidation_price: float | None = None
    knowledge_context: dict | None = None


class DecisionProvider(Protocol):
    """Read-only paired inference. The engine alone can publish or simulate a fill."""

    name: str

    def decide(self, snapshots: Mapping[str, dict[str, Any]]) -> Mapping[str, Decision | Mapping[str, Any]]:
        ...


class Market(Protocol):
    def snapshot(self, symbol: str) -> dict: ...
    def health(self) -> dict: ...


class ProviderError(RuntimeError):
    """A diagnostic produced by a decision adapter for display in the app."""


class RecordNotFound(ValueError):
    """An explicitly addressed session, signal, or trade does not exist."""


class SyntheticProvider:
    name = "synthetic-demo"

    def decide(self, snapshots: Mapping[str, dict[str, Any]]) -> dict[str, Decision]:
        decisions = {}
        for symbol, snapshot in snapshots.items():
            direction = 1 if symbol == "BTCUSDT" else -1
            if not snapshot.get("fresh"):
                decisions[symbol] = Decision("WAIT", "Тестовые котировки ещё недоступны")
                continue
            decisions[symbol] = Decision(
                "LONG" if direction > 0 else "SHORT",
                "Тестовый сценарий для проверки интерфейса и симулятора",
                evidence=("Синтетический поток",),
            )
        return decisions


@dataclass
class PendingCycle:
    session_id: str
    number: int
    scheduled_at: int
    started_at: int
    snapshots: dict[str, dict]
    future: Future

    @property
    def deadline_at(self) -> int:
        return self.scheduled_at + ANALYSIS_DEADLINE_SECONDS * 1000


class Engine:
    def __init__(self, market: Market, db_path: str | Path,
                 provider: DecisionProvider | None = None, *,
                 risk: RiskSettings | None = None, clock_ms: Callable[[], int] = now_ms,
                 synchronous_provider: bool = False, trade_horizon_seconds: int | None = None,
                 close_on_net_profit: bool = False, continuous: bool = False,
                 capital: CapitalSettings | None = None, trade_limit: int | None = None,
                 avoid_funding: bool = False, trail_profit_third: bool = False,
                 entry_until_ms: int | None = None, strict_trade_deadline: bool = False,
                 signal_grader: Callable[[str, dict], dict] | None = None,
                 protection_profiles: Mapping[str, str] | None = None, strategy_factories=None):
        if trade_horizon_seconds is not None and (
            type(trade_horizon_seconds) is not int or trade_horizon_seconds <= 0
        ):
            raise ValueError("Срок тестовой сделки должен быть целым положительным числом секунд")
        if trade_limit is not None and (type(trade_limit) is not int or trade_limit <= 0):
            raise ValueError("Лимит сделок должен быть целым положительным числом")
        if avoid_funding and trade_horizon_seconds is None:
            raise ValueError("Для проверки окна фандинга нужно ограничение длительности")
        self.market = market
        self.risk = risk or RiskSettings()
        self._notional_cap = self.risk.quote_notional if risk is not None else None
        self._clock = clock_ms
        self._synchronous_provider = synchronous_provider
        self.trade_horizon_seconds = trade_horizon_seconds
        self.trade_limit = trade_limit
        self.avoid_funding = avoid_funding
        self.trail_profit_third = trail_profit_third
        self.entry_until_ms = entry_until_ms
        self.strict_trade_deadline = strict_trade_deadline
        self.signal_grader = signal_grader
        self.protection_profiles = dict(protection_profiles or {})
        self.close_on_net_profit = close_on_net_profit
        self.continuous = continuous
        self._strategy_factories = dict(strategy_factories or {})
        self._external_scan = None
        self._external_bucket = None
        self._external_retry_at = None
        self._strategy_detail = ""
        self._level_bucket = None
        self._last_depth_exit = {}
        self.session_seconds = SESSION_SECONDS
        self._last_observation: dict[str, tuple] = {}
        self._source = self.market.health().get("source", "replay")
        self.provider = provider if provider is not None else (
            SyntheticProvider() if self._source == "replay" else None
        )
        self._provider_name = self.provider.name if self.provider else "offline"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending: PendingCycle | None = None
        self._inflight: Future | None = None
        self._provider_error: str | None = None
        self._scheduler_error = False
        self._closed = False
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._migrate_trades()
        self.experience = Experience(self._db)
        if hasattr(self.provider, "experience"):
            self.provider.experience = self.experience
        from .paper_orders import PaperOrders

        stored = self._db.execute("SELECT balance,leverage,after_trade FROM paper_capital WHERE id=1").fetchone()
        self.capital = CapitalSettings(stored["balance"], stored["leverage"]) if stored else capital
        self.capital_after_trade = stored["after_trade"] if stored else 0
        self.paper = PaperOrders(self)
        retire_ema_session = False
        if self._strategy_factories:
            stored_choice = self._db.execute("SELECT strategy FROM assistant_preferences WHERE id=1").fetchone()
            if stored_choice and stored_choice["strategy"] in self._strategy_factories:
                self._configure_strategy(self._strategy_factories[stored_choice["strategy"]]())
            else:
                self._configure_strategy(self.provider)
                if stored_choice and stored_choice["strategy"] == EMA_CHART_PROFILE:
                    retire_ema_session = True
                elif not stored_choice and self._selected_strategy() == level_hold.PROFILE:
                    # The former Bybit default used the 90-minute session and had no saved choice.
                    session = self._active_session()
                    retire_ema_session = bool(session and session["ends_at"] - session["started_at"] == SESSION_SECONDS * 1000)
        self._restore(retire_ema_session=retire_ema_session)

    def _migrate_trades(self) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("DROP INDEX IF EXISTS one_open_trade")
            if any(column["name"] in ("deadline_at", "signal_id") and column["notnull"]
                   for column in self._db.execute("PRAGMA table_info(trades)")):
                self._db.execute("ALTER TABLE trades RENAME TO old_trades")
                self._db.execute(TRADE_TABLE)
                self._db.execute(
                    "INSERT INTO trades SELECT id,signal_id,session_id,symbol,action,status,opened_at,"
                    "CASE WHEN status='OPEN' THEN NULL ELSE deadline_at END,closed_at,details "
                    "FROM old_trades ORDER BY rowid"
                )
                self._db.execute("DROP TABLE old_trades")
                for index in TRADE_INDEXES:
                    self._db.execute(index)

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Планировщик закрыт")
            if self._synchronous_provider:
                raise RuntimeError("Синхронный провайдер предназначен для пошагового повтора")
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="terminal-scheduler", daemon=True)
                self._thread.start()

    def set_provider(self, provider: DecisionProvider | None) -> None:
        with self._lock:
            if self._closed:
                raise ValueError("Планировщик закрыт.")
            if self._active_session() is not None or (self._inflight is not None and not self._inflight.done()):
                raise ValueError("Заверши текущую сессию и дождись окончания анализа перед сменой модели.")
            self.provider = provider if provider is not None else (
                SyntheticProvider() if self._source == "replay" else None
            )
            if hasattr(self.provider, "experience"):
                self.provider.experience = self.experience
            self._provider_name = self.provider.name if self.provider else "offline"
            self._provider_error = None

    def _configure_strategy(self, provider):
        previous = self.provider
        self.provider = provider
        self.continuous = True
        self.trade_horizon_seconds = provider.holding_seconds
        self.session_seconds = getattr(provider, "session_seconds", SESSION_SECONDS)
        self.avoid_funding = self._source == "bybit"
        self.strict_trade_deadline = True
        self._provider_name = provider.name
        self._provider_error = None
        self._strategy_detail = ""
        self._external_scan = None
        self._external_bucket = None
        self._external_retry_at = None
        self._level_bucket = None
        self._last_observation.clear()
        if enable_level_tape := getattr(self.market, "set_level_tape", None):
            enable_level_tape(self._selected_strategy() == level_hold.PROFILE)
        if previous is not provider and getattr(previous, "external_scan", False):
            previous.close()

    def _selected_strategy(self):
        return getattr(self.provider, "strategy_id", getattr(self.provider, "execution_profile", None))

    def strategies(self):
        from .strategy_catalog import load_catalog

        with self._lock:
            document = load_catalog() if self._strategy_factories else {"strategies": []}
            cards = [card for card in document["strategies"] if card["id"] in self._strategy_factories]
            return {**document, "strategies": cards, "selected": self._selected_strategy(),
                    "can_change": bool(self._strategy_factories) and self._active_session() is None
                    and not bool(self._db.execute("SELECT 1 FROM trades WHERE status='OPEN' LIMIT 1").fetchone())}

    def choose_strategy(self, choice):
        with self._lock, self._db:
            if not isinstance(choice, str) or choice not in self._strategy_factories:
                raise ValueError("Эта стратегия недоступна")
            if choice == self._selected_strategy():
                return self.strategies()
            if not self.strategies()["can_change"]:
                raise ValueError("Заверши сессию и закрой позицию перед сменой стратегии")
            provider = self._strategy_factories[choice]()
            self._db.execute("INSERT INTO assistant_preferences VALUES (1,?) ON CONFLICT(id) "
                             "DO UPDATE SET strategy=excluded.strategy", (choice,))
            self._configure_strategy(provider)
            self._wake.set()
            return self.strategies()

    def set_experimental_protection(self, enabled: bool) -> None:
        profiles = load_profiles() if enabled else {}
        with self._lock:
            self.protection_profiles = profiles

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        with self._lock:
            if not self._closed:
                if getattr(self.provider, "external_scan", False):
                    self.provider.close()
                self._db.close()
                self._closed = True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                with self._lock, self._db:
                    self._scheduler_error = True
                    self._log("ERROR", f"Ошибка планировщика ({type(exc).__name__})")
                if self._stop.wait(1):
                    break
            else:
                if self._scheduler_error:
                    with self._lock:
                        self._scheduler_error = False
            self._wake.wait(0.25)
            self._wake.clear()

    def _restore(self, *, retire_ema_session=False) -> None:
        with self._lock, self._db:
            now = self._clock()
            session = self._active_session()
            if retire_ema_session:
                selected = self._selected_strategy()
                if selected is None:
                    self._db.execute("DELETE FROM assistant_preferences WHERE id=1 AND strategy=?", (EMA_CHART_PROFILE,))
                else:
                    self._db.execute("UPDATE assistant_preferences SET strategy=? WHERE id=1 AND strategy=?",
                                     (selected, EMA_CHART_PROFILE))
            self._db.execute(
                "UPDATE signals SET status=CASE WHEN expires_at<=? THEN 'EXPIRED' ELSE 'CANCELLED' END "
                "WHERE status='ACTIVE'", (now,),
            )
            if session and session["source"] != self._source:
                self._finish_session(session, now, "Источник данных изменился при перезапуске")
            elif session and now >= session["ends_at"]:
                self._finish_session(session, session["ends_at"], "Время сессии истекло")
            elif session and retire_ema_session:
                self._finish_session(session, now, "Профиль EMA снят с ассистента")
            elif session:
                self._log("INFO", "Сессия восстановлена после перезапуска", session["id"])
                previous_cycle = (session["next_cycle_at"] - session["started_at"]) // (CYCLE_SECONDS * 1000)
                if not self.continuous and session["status"] == "RUNNING" and session["cycle_count"] and not self._db.execute(
                    "SELECT 1 FROM signals WHERE session_id=? AND cycle_no=? LIMIT 1", (session["id"], previous_cycle),
                ).fetchone():
                    self._log("WARN", f"Результат цикла {previous_cycle} не сохранён до перезапуска", session["id"])
            for row in self._db.execute("SELECT * FROM trades WHERE status='OPEN'").fetchall():
                trade = record(row)
                if trade["source"] != self._source:
                    self._close_without_quote(trade, now, "NO_QUOTE")
                elif trade.get("order_id") or trade.get("execution_profile") in TIMED_PROFILES:
                    cap = trade["opened_at"] + MAX_HOLD_SECONDS * 1000
                    if trade["deadline_at"] is None or trade["deadline_at"] > cap:
                        self._db.execute("UPDATE trades SET deadline_at=? WHERE id=?", (cap, trade["id"]))
            rows = self._db.execute(
                "SELECT t.* FROM trades t LEFT JOIN trade_experience e ON e.trade_id=t.id "
                "WHERE t.status='CLOSED' AND e.trade_id IS NULL ORDER BY t.closed_at, t.rowid",
            ).fetchall()
            for row in rows:
                trade = record(row)
                self.experience.settle(trade, trade["closed_at"], self._trade_details(trade))
            self.experience.backfill_reviews()

    def _log(self, level: str, message: str, session_id: str | None = None) -> None:
        self._db.execute(
            "INSERT INTO logs(created_at,level,message,session_id) VALUES (?,?,?,?)",
            (self._clock(), level, message, session_id),
        )

    def _active_session(self) -> dict | None:
        row = self._db.execute("SELECT * FROM sessions WHERE status IN ('RUNNING','PAUSED')").fetchone()
        return dict(row) if row else None

    def _find_session(self, session_id: str) -> dict:
        row = self._db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            raise RecordNotFound("Сессия не найдена")
        return dict(row)

    def session(self, session_id: str) -> dict:
        with self._lock:
            return self._find_session(session_id)

    def session_report(self, session_id: str) -> dict:
        with self._lock:
            return {
                "session": self._find_session(session_id),
                "stats": self.stats(session_id),
                "signals": self.list_signals(session_id, limit=500),
                "trades": self.list_trades(session_id, limit=500),
                "orders": self.paper.orders(limit=500) if session_id == self.paper.session_id else [],
            }

    def _current_session(self, session_id: str | None) -> dict | None:
        session = self._active_session()
        if session_id is not None and (session is None or session["id"] != session_id):
            self._find_session(session_id)
            raise ValueError("Указанная сессия больше не активна")
        return session

    def _finish_session(self, session: dict, ended_at: int, reason: str) -> None:
        session_id = session["id"]
        self._db.execute(
            "UPDATE sessions SET status='STOPPED', ended_at=?, next_cycle_at=NULL WHERE id=?",
            (ended_at, session_id),
        )
        self._cancel_active_signals(session_id, ended_at)
        self._discard_cycle("сессия завершена")
        self._log("INFO", reason, session_id)

    def _discard_cycle(self, reason: str) -> None:
        if self._pending is not None:
            self._log("INFO", f"Цикл {self._pending.number} отменён: {reason}", self._pending.session_id)
            self._pending = None

    def _cancel_active_signals(self, session_id: str, now: int) -> None:
        self._db.execute(
            "UPDATE signals SET status=CASE WHEN expires_at<=? THEN 'EXPIRED' ELSE 'CANCELLED' END "
            "WHERE session_id=? AND status='ACTIVE'", (now, session_id),
        )

    def start_session(self) -> dict:
        with self._lock, self._db:
            current = self._active_session()
            now = self._clock()
            if current and now >= current["ends_at"]:
                self._finish_session(current, current["ends_at"], "Время сессии истекло")
                current = None
            if current:
                raise ValueError("Торговая сессия уже активна")
            session_id = str(uuid4())
            self._db.execute(
                "INSERT INTO sessions(id,status,started_at,ends_at,next_cycle_at,source) VALUES (?,?,?,?,?,?)",
                (session_id, "RUNNING", now, now + self.session_seconds * 1000, now, self._source),
            )
            self._provider_error = None
            self._external_bucket = None
            self._external_retry_at = None
            self._level_bucket = None
            self._strategy_detail = ""
            self._last_observation.clear()
            self._log("INFO", "Сессия запущена", session_id)
            self._wake.set()
            return self._find_session(session_id)

    def pause_session(self, session_id: str | None = None) -> dict:
        with self._lock, self._db:
            session = self._current_session(session_id)
            now = self._clock()
            if not session or session["status"] != "RUNNING" or now >= session["ends_at"]:
                raise ValueError("Нет запущенной сессии")
            self._db.execute("UPDATE sessions SET status='PAUSED' WHERE id=?", (session["id"],))
            self._cancel_active_signals(session["id"], now)
            self._discard_cycle("сессия на паузе")
            self._log("INFO", "Сессия приостановлена", session["id"])
            return self._find_session(session["id"])

    def resume_session(self, session_id: str | None = None) -> dict:
        with self._lock, self._db:
            session = self._current_session(session_id)
            now = self._clock()
            if not session or session["status"] != "PAUSED" or now >= session["ends_at"]:
                raise ValueError("Нет сессии на паузе")
            cadence = CYCLE_SECONDS * 1000
            anchor = session["started_at"]
            next_time = now if self.continuous else max(
                session["next_cycle_at"], anchor + ((now - anchor + cadence - 1) // cadence) * cadence)
            self._db.execute(
                "UPDATE sessions SET status='RUNNING', next_cycle_at=? WHERE id=?",
                (next_time, session["id"]),
            )
            self._log("INFO", "Сессия возобновлена", session["id"])
            self._last_observation.clear()
            self._wake.set()
            return self._find_session(session["id"])

    def stop_session(self, session_id: str | None = None) -> dict:
        with self._lock, self._db:
            session = self._current_session(session_id)
            if not session:
                raise ValueError("Нет активной сессии")
            self._finish_session(session, min(self._clock(), session["ends_at"]), "Сессия завершена")
            return self._find_session(session["id"])

    def settings(self) -> dict:
        capital = self.capital_view()
        profile = getattr(self.provider, "execution_profile", None)
        external = profile == SERCRYPTO_PROFILE
        tape = profile == level_hold.PROFILE
        risk_limit = (capital["available_usdt"] * self.provider.rules.risk_fraction if external
                      else float(self._signal_risk_cap(profile == EMA_CHART_PROFILE)))
        if tape:
            risk_limit = min(.50, max(0., capital["available_usdt"]*.01))
        return {
            "session_seconds": self.session_seconds,
            "cycle_seconds": 300 if external else 10 if tape else 0 if self.continuous else CYCLE_SECONDS,
            "analysis_mode": "screen" if external else "tape" if tape else "continuous" if self.continuous else "scheduled",
            "analysis_target_seconds": None if self.continuous else ANALYSIS_TARGET_SECONDS,
            "analysis_deadline_seconds": None if self.continuous else ANALYSIS_DEADLINE_SECONDS,
            "horizon_seconds": self.trade_horizon_seconds, "forecast_horizon_seconds": forecast.HORIZON_SECONDS,
            "leverage": capital["leverage"], "capital": capital,
            "strategy_profile": self._selected_strategy(), "signal_max_loss_usdt": risk_limit,
            "execution_costs": ({"maker_fee_pct": float(level_hold.MAKER*100),
                                 "taker_fee_pct": float(level_hold.TAKER*100),
                                 "market_slippage_pct": float(level_hold.SLIPPAGE*100),
                                 "exit_before_funding": True} if tape else None),
            "entry_ttl_seconds": (ENTRY_WINDOW_MS//1000 if external else level_hold.SIGNAL_MS//1000 if tape
                                  else 45 if profile == EMA_CHART_PROFILE else self.risk.signal_ttl_seconds),
            "limit_ttl_seconds": level_hold.LIMIT_MS//1000 if tape else None,
            "profit_exit_after_seconds": level_hold.PROFIT_EXIT_DELAY_MS//1000 if tape or external else None,
            "manual_profit_exit_after_seconds": level_hold.PROFIT_EXIT_DELAY_MS//1000,
            "manual_horizon_seconds": MAX_HOLD_SECONDS,
            "max_entry_drift_bps": float(MAX_ENTRY_DRIFT * 10_000),
            "quote_max_age_ms": MAX_QUOTE_AGE_MS,
            "risk": {key: float(value) if isinstance(value, Decimal) else value
                     for key, value in asdict(self.risk).items()},
        }

    @property
    def leverage(self):
        return self.capital.leverage if self.capital else LEVERAGE

    def capital_view(self):
        with self._lock:
            wallet = self.paper.wallet()
            unit_cost = order_capital(Decimal(1), self.leverage, self.risk.fee_rate, -1)
            limit = max(Decimal(0), number(wallet["available"])) / unit_cost
            cap = self._notional_cap if self.capital else self.risk.quote_notional
            if cap is not None:
                limit = min(limit, cap)
            return {"balance_usdt": wallet["initial"], "current_balance_usdt": wallet["balance"],
                    "available_usdt": wallet["available"], "margin_usdt": wallet["margin"],
                    "reserved_usdt": wallet["reserved"],
                    "leverage": self.leverage, "max_notional_usdt": as_json_number(limit)}

    def update_leverage(self, leverage):
        with self._lock:
            return self.update_capital(self.paper.initial_balance, leverage)

    def update_capital(self, balance, leverage):
        capital = CapitalSettings(balance, leverage)
        with self._lock:
            if capital == self.capital:
                return self.capital_view()
            current = self.paper.initial_balance
            after = self.capital_after_trade
            if capital.balance != current:
                if (self._db.execute("SELECT 1 FROM trades WHERE status='OPEN' LIMIT 1").fetchone()
                        or self.paper._pending() or self._level_order_active()):
                    raise ValueError("Для изменения баланса закройте позиции и отмените ожидающие ордера")
                after = self._db.execute("SELECT COALESCE(MAX(rowid),0) FROM trades").fetchone()[0]
            with self._db:
                self._db.execute("INSERT INTO paper_capital VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                                 "balance=excluded.balance,leverage=excluded.leverage,after_trade=excluded.after_trade",
                                 (str(capital.balance), capital.leverage, after))
                self._db.execute("UPDATE signals SET status='CANCELLED', details=json_set(details,"
                                 "'$.cancellation_reason',?,'$.capital_changed',1) WHERE status='ACTIVE' "
                                 "AND COALESCE(json_extract(details,'$.limit_state'),'') NOT IN ('QUEUED','RESTING')",
                                 ("Баланс или плечо изменились",))
            self.capital, self.capital_after_trade = capital, after
            self._last_observation.clear()
            self._wake.set()
            return self.capital_view()

    def instrument_lot(self, symbol):
        if self.capital is None or self._source != "bybit":
            return None
        lookup = getattr(self.market, "instrument_lot", None)
        lot = lookup(symbol) if lookup else None
        if lot is None:
            raise ValueError("Ожидаем минимальный объём и маржинальные параметры Bybit")
        return lot

    def status(self) -> dict:
        with self._lock:
            session = self._active_session()
            now = self._clock()
            if session is None:
                row = self._db.execute("SELECT * FROM sessions WHERE status!='MANUAL' ORDER BY rowid DESC LIMIT 1").fetchone()
                session = dict(row) if row else None
            status = session["status"] if session else "IDLE"
            health = self.market.health()
            external = getattr(self.provider, "external_scan", False)
            tape = self._selected_strategy() == level_hold.PROFILE
            no_feed = health.get("fresh") is False and not (
                self.continuous and any(item["fresh"] for item in health.get("symbols", {}).values()))
            feed_unavailable = health.get("status") in {"starting", "stopped", "reconnecting", "error"}
            markets = health.get("symbols")
            tape_unavailable = tape and (feed_unavailable or (not any(
                markets.get(symbol, {}).get("fresh") for symbol in level_hold.SYMBOLS
            ) if markets is not None else no_feed))
            error = ("Ошибка планировщика" if self._scheduler_error else self._provider_error
                     or ("Поток Bybit для стратегии недоступен" if tape_unavailable else None))
            if status == "RUNNING" and (
                not self.provider or error or (external and self._source != "bybit")
                or (not external and not tape and (feed_unavailable or no_feed))
            ):
                status = "DEGRADED"
            strategy_quotes = {}
            if external or tape:
                execution_profile = level_hold.PROFILE if tape else SERCRYPTO_PROFILE
                watched = self._db.execute(
                    "SELECT symbol FROM trades WHERE status='OPEN' AND json_extract(details,'$.execution_profile')=? "
                    "UNION SELECT symbol FROM signals WHERE status='ACTIVE' AND expires_at>? "
                    "AND json_extract(details,'$.execution_profile')=?", (execution_profile, now, execution_profile))
                strategy_quotes = {row["symbol"]: self.execution_snapshot(row["symbol"], execution_profile) for row in watched}
            return {
                "status": status, "session": session,
                "provider": {"name": self._provider_name, "ready": self.provider is not None and error is None,
                             "error": error},
                "server_ts": now, "session_seconds": self.session_seconds,
                "strategy_profile": self._selected_strategy(),
                "strategy_detail": self._strategy_detail,
                "strategy_quotes": strategy_quotes,
                "capital": self.capital_view(),
                "cycle_seconds": 300 if external else 10 if tape else 0 if self.continuous else CYCLE_SECONDS,
                "analysis_mode": "screen" if external else "tape" if tape else "continuous" if self.continuous else "scheduled",
                "horizon_seconds": self.trade_horizon_seconds, "forecast_horizon_seconds": forecast.HORIZON_SECONDS, "leverage": self.leverage,
            }

    def _fresh_snapshot(self, snapshot: Mapping[str, Any], now: int) -> bool:
        ts = snapshot.get("ts")
        return (
            snapshot.get("fresh") is True and type(ts) is int and -2000 <= now - ts <= MAX_QUOTE_AGE_MS
            and snapshot.get("source") == self._source
        )

    def _snapshot(self, symbol: str, *, for_decision=False) -> dict:
        try:
            get_snapshot = getattr(self.market, "decision_snapshot", self.market.snapshot) if for_decision else self.market.snapshot
            snapshot = get_snapshot(symbol)
            if snapshot.get("symbol") != symbol:
                raise ValueError("Неверный инструмент")
            # Snapshot contracts are JSON objects. Clone them for the journal/provider boundary.
            return json.loads(encode(snapshot))
        except (TypeError, ValueError, AttributeError, OSError, RuntimeError):
            return {"symbol": symbol, "source": self._source, "fresh": False}

    def execution_snapshot(self, symbol, profile=None):
        if profile == level_hold.PROFILE and symbol in level_hold.SYMBOLS:
            return self.market.level_tape.snapshot(symbol, self._clock())
        if (profile == SERCRYPTO_PROFILE or symbol not in market_symbols(self._source)) and getattr(self.provider, "external_scan", False):
            return self.provider.snapshot(symbol)
        return self._snapshot(symbol)

    def tick(self) -> None:
        """Advance paper trades and sessions once. Normally called by the scheduler."""
        with self._lock, self._db:
            now = self._clock()
            tape = self._selected_strategy() == level_hold.PROFILE
            if tape:
                self.market.level_tape.advance(now)
            if getattr(self.provider, "external_scan", False):
                watched = self._db.execute(
                    "SELECT symbol FROM trades WHERE status='OPEN' AND json_extract(details,'$.execution_profile')=? "
                    "UNION SELECT symbol FROM signals WHERE status='ACTIVE' AND expires_at>? "
                    "AND json_extract(details,'$.execution_profile')=?", (SERCRYPTO_PROFILE, now, SERCRYPTO_PROFILE))
                self.provider.track([row["symbol"] for row in watched], now)
            self._update_trades(now)
            self.paper.advance(now)
            self._settle_forecasts(now)
            if tape and (active := self._active_session()) and active["status"] == "RUNNING":
                self._advance_level_order(active, now)
            self._db.execute("UPDATE signals SET status='EXPIRED' WHERE status='ACTIVE' AND expires_at<=?", (now,))
            session = self._active_session()
            if session is None:
                return
            if now >= session["ends_at"]:
                self._finish_session(session, session["ends_at"], "Время сессии истекло")
                return
            if session["status"] == "PAUSED":
                return
            if tape:
                self._scan_level_hold(session, now)
                return
            self._revalidate_active_signals(session["id"], now)
            if getattr(self.provider, "external_scan", False):
                self._scan_external_market(session, now)
                return
            if self.continuous:
                self._scan_continuously(session, now)
                return
            self._poll_cycle(session, now)
            if now >= session["next_cycle_at"]:
                self._start_cycle(session, now)
            self._poll_cycle(session, self._clock())

    def _scan_external_market(self, session, now):
        pending = self._external_scan
        if pending is not None:
            session_id, started, future = pending
            if not future.done():
                return
            self._external_scan = None
            if session_id == session["id"]:
                try:
                    candidates, detail, awaiting_data = future.result()
                except Exception as exc:
                    self._provider_error = "Скринер SerCrypto ждёт данные Bybit"
                    self._strategy_detail = self._provider_error
                    self._log("WARN", f"SerCrypto: {bounded_text(str(exc), 150)}", session_id)
                else:
                    self._strategy_detail = detail
                    self._provider_error = None
                    if awaiting_data and now < started//300_000*300_000+72_000:
                        self._external_retry_at = now+3_000
                        return
                    if candidates:
                        snapshots = {symbol: candidate[0] for symbol, candidate in candidates.items()}
                        number_ = max(session["cycle_count"], self._db.execute(
                            "SELECT COALESCE(MAX(cycle_no),0) FROM signals WHERE session_id=?",
                            (session_id,)).fetchone()[0])+1
                        cycle = PendingCycle(session_id, number_, started, now, snapshots, future)
                        for symbol, (_, decision) in candidates.items():
                            if self._db.execute(
                                "SELECT 1 FROM trades WHERE symbol=? AND json_extract(details,'$.setup_key')=?",
                                (symbol, decision.setup_key)).fetchone():
                                continue
                            values = self._evaluate(session, symbol, cycle, decision, now)
                            actionable = values["action"] == "LONG"
                            self._save_signal(cycle, symbol, values, now, max(0, now-started))
                            if actionable:
                                break
                    self._db.execute("UPDATE sessions SET cycle_count=cycle_count+1 WHERE id=?", (session_id,))
        if now+self.trade_horizon_seconds*1000 >= session["ends_at"]:
            self._strategy_detail = "До конца сессии не хватает времени для нового входа."
            return
        if self._db.execute("SELECT 1 FROM trades WHERE status='OPEN' UNION SELECT 1 FROM signals "
                            "WHERE status='ACTIVE' LIMIT 1").fetchone():
            return
        bucket = now//300_000*300_000
        retry_due = self._external_retry_at is not None and self._external_retry_at <= now < bucket+75_000
        if bucket == self._external_bucket and not retry_due:
            return
        self._external_retry_at = None
        self._external_bucket = bucket
        self._strategy_detail = "SerCrypto проверяет альткоины Bybit."
        future = Future()
        provider, funds, leverage = self.provider, self.paper.available(), self.leverage
        self._external_scan = session["id"], now, future

        def work():
            try:
                future.set_result(provider.scan_market(now, funds, leverage))
            except Exception as exc:
                future.set_exception(exc)
            self._wake.set()

        threading.Thread(target=work, name="sercrypto-scanner", daemon=True).start()

    def _level_daily_progress(self, now):
        day = now//level_hold.DAY_MS*level_hold.DAY_MS
        rows = self._db.execute(
            "SELECT json_extract(details,'$.pnl_net') FROM trades WHERE status='CLOSED' "
            "AND closed_at>=? AND closed_at<? AND json_extract(details,'$.execution_profile')=? "
            "ORDER BY closed_at,rowid", (day, day+level_hold.DAY_MS, level_hold.PROFILE),
        ).fetchall()
        limit = level_hold.DAILY_TRADES
        if len(rows) >= limit and sum(number(row[0] or 0) for row in rows[:limit]) > level_hold.EXTENSION_PROFIT:
            limit = level_hold.EXTENDED_DAILY_TRADES
        return len(rows), limit

    @staticmethod
    def _level_day_end(now):
        return (now//level_hold.DAY_MS+1)*level_hold.DAY_MS

    def _level_order_active(self):
        return self._db.execute(
            "SELECT 1 FROM trades WHERE status='OPEN' AND json_extract(details,'$.execution_profile')=? "
            "UNION SELECT 1 FROM signals WHERE status='ACTIVE' AND expires_at>? "
            "AND json_extract(details,'$.limit_state') IN ('QUEUED','RESTING') LIMIT 1",
            (level_hold.PROFILE, self._clock()),
        ).fetchone() is not None

    def _check_level_limits(self, session, now):
        self._check_limits(session["id"], now, sercrypto=True)
        closed, limit = self._level_daily_progress(now)
        if closed >= limit:
            raise ValueError(f"Закрыто {limit} сделок по стратегии. Следующие входы с 00:00 UTC.")
        if self.paper._pending():
            raise ValueError("Сначала исполни или отмени ожидающие виртуальные ордера")
        return closed, limit

    def _level_plan(self, symbol, idea, quote, now, *, leverage=None):
        if not self._fresh_snapshot(quote, now):
            raise ValueError("Ожидаем свежую котировку Bybit")
        funding = quote.get("next_funding_at_ms")
        if not funding or funding <= now+120_000:
            raise ValueError("Фандинг близко или время фандинга неизвестно")
        lot = self.instrument_lot(symbol)
        if lot is None:
            raise ValueError("Ожидаем торговые параметры Bybit")
        if leverage is None:
            leverage = self.leverage
        entry, stop, target, tick, size, reserve, loss = level_hold.levels(
            idea, quote, lot, self.paper.available(), leverage)
        side = idea["direction"]
        win = size*(side*(target-entry)-level_hold.MAKER*(entry+target))
        return {"entry_low": as_json_number(entry), "entry_high": as_json_number(entry),
                "stop_loss": as_json_number(stop), "take_profit": as_json_number(target),
                "risk_usdt": as_json_number(loss), "reward_risk": as_json_number(win/loss),
                "cost_preview": self._cost_preview(side, entry, stop, target, size, quote, passive=True),
                "price_step": as_json_number(tick), **self._capital_plan(entry, size, reserve, leverage=leverage)}

    def _cost_preview(self, side, entry, stop, target, qty, quote, *, passive=False, fee_rate=None, slippage=None):
        bid, ask, mid = self._quote_values(quote)
        exit_fee = level_hold.TAKER if passive else self.risk.fee_rate if fee_rate is None else fee_rate
        entry_fee = level_hold.MAKER if passive else exit_fee
        slip = level_hold.SLIPPAGE if passive else self.risk.slippage_rate if slippage is None else slippage
        stop_fill = stop*(1-side*slip)
        target_fill = target if passive else target*(1-side*slip)
        entry_cost, stop_cost, target_cost = qty*entry*entry_fee, qty*stop_fill*exit_fee, qty*target_fill*entry_fee
        prices = {
            "entry_fee_usdt": entry_cost, "stop_fee_usdt": stop_cost, "target_fee_usdt": target_cost,
            "stop_slippage_usdt": qty*abs(stop_fill-stop), "spread_pct": (ask-bid)/mid*100,
            "loss_at_stop_usdt": qty*side*(entry-stop_fill)+entry_cost+stop_cost,
            "net_at_target_usdt": qty*side*(target_fill-entry)-entry_cost-target_cost,
            "entry_fee_pct": entry_fee*100, "stop_fee_pct": exit_fee*100, "target_fee_pct": entry_fee*100,
        }
        return {key: as_json_number(value) for key, value in prices.items()}

    def _level_chart_context(self, symbol, at, side, plan):
        from .level_chart import WINDOWS, assess_chart

        reader = getattr(self.market, "candles", None)
        candles = {interval: reader(symbol, interval, length+2) for interval, length in WINDOWS.items()} if reader else {}
        return assess_chart(candles, at, side, plan["entry_low"], plan["stop_loss"], plan["take_profit"])

    def _recheck_level_plan(self, signal, now):
        symbol = signal["symbol"]
        idea = signal["knowledge_context"]
        quote = self.execution_snapshot(symbol, level_hold.PROFILE)
        plan = self._level_plan(symbol, idea, quote, now, leverage=signal["leverage"])
        stop, side = number(signal["stop_loss"]), idea["direction"]
        since = idea["signal_at_ms"]+1
        recent = self.market.level_tape.quotes(symbol, since, now)
        if level_hold.stop_touched(quote, stop, side) or any(
                level_hold.stop_touched(sample, stop, side) for sample in recent):
            raise ValueError("Цена уже дошла до стопа из сигнала. Вход отменён")
        return plan

    def _scan_level_hold(self, session, now):
        at = now//10_000*10_000-1
        if at == self._level_bucket:
            return
        if self._db.execute("SELECT 1 FROM signals WHERE session_id=? AND status='ACTIVE' LIMIT 1",
                            (session["id"],)).fetchone():
            return
        self._level_bucket = at
        try:
            closed, limit = self._check_level_limits(session, now)
        except ValueError as exc:
            self._strategy_detail = str(exc)
            return
        if now+level_hold.DELAY_MS >= session["ends_at"]:
            self._strategy_detail = "До конца сессии не осталось времени на выставление лимита."
            return
        if now+self.trade_horizon_seconds*1000+level_hold.SIGNAL_MS+5_000 >= self._level_day_end(now):
            self._strategy_detail = "Окно новых входов закрыто перед концом торгового дня UTC."
            return
        ideas = []
        ready = 0
        for symbol in level_hold.SYMBOLS:
            rows = self.market.level_tape.quotes(symbol, at-299_000, at)
            if not rows or rows[0]["ts"] > at-285_000 or rows[-1]["ts"] != at:
                continue
            ready += 1
            if not (idea := level_hold.detect(rows, at)):
                continue
            recent = self._db.execute(
                "SELECT 1 FROM signals WHERE symbol=? AND action=? AND created_at>=? "
                "AND json_extract(details,'$.execution_profile')=?",
                (symbol, "LONG" if idea["direction"] > 0 else "SHORT", now-300_000, level_hold.PROFILE),
            ).fetchone()
            if not recent:
                ideas.append((idea["score"], symbol, idea))
        detail = (f"Лента Bybit · проверено {ready}/{len(level_hold.SYMBOLS)} монет · "
                  f"закрыто сегодня {closed}/{limit}." if ready else
                  "Собираем ленту Bybit. Для сигнала требуется около пяти минут свежих данных.")
        for _, symbol, idea in sorted(ideas, key=lambda x: (-x[0], x[1])):
            snapshot = self.execution_snapshot(symbol, level_hold.PROFILE)
            try:
                plan = self._level_plan(symbol, idea, snapshot, now)
            except ValueError as exc:
                detail = f"{symbol} · {exc}."
                continue
            number_ = session["cycle_count"]+1
            pending = PendingCycle(session["id"], number_, at, now, {symbol: snapshot}, Future())
            self._save_signal(pending, symbol, {
                **plan, "action": "LONG" if idea["direction"] > 0 else "SHORT",
                "reason": "Цена удержала недавний уровень под давлением. Ждём 30 секунд перед лимитным входом.",
                "knowledge_version": self.provider.knowledge_version, "execution_profile": level_hold.PROFILE,
                "knowledge_context": {"scenario": level_hold.PROFILE, "signal_at_ms": at, **idea},
                "chart_context": self._level_chart_context(symbol, at, idea["direction"], plan),
                "expires_at": min(at+1+level_hold.SIGNAL_MS, session["ends_at"]),
                "entry_ready_at": at+1+level_hold.DELAY_MS,
                "entry_kind": "POST_ONLY",
            }, now, max(0, now-at))
            self._db.execute("UPDATE sessions SET cycle_count=? WHERE id=?", (number_, session["id"]))
            self._strategy_detail = detail
            return
        self._strategy_detail = detail

    def _advance_level_order(self, session, now):
        row = self._db.execute(
            "SELECT * FROM signals WHERE session_id=? AND status='ACTIVE' "
            "AND json_extract(details,'$.limit_state') IN ('QUEUED','RESTING') LIMIT 1", (session["id"],),
        ).fetchone()
        if not row:
            return
        order = record(row)
        if now < order["entry_ready_at"]:
            return
        symbol = order["symbol"]
        try:
            self._check_level_limits(session, now)
            if order["limit_state"] == "QUEUED":
                if now >= min(order["expires_at"], session["ends_at"]):
                    return
                idea = order["knowledge_context"]
                plan = self._recheck_level_plan(order, now)
                expires = min(now+level_hold.LIMIT_MS, session["ends_at"], self._level_day_end(now))
                self._store_signal_plan(order, {
                    **plan, "limit_state": "RESTING", "limit_posted_at": now,
                    "chart_context": self._level_chart_context(symbol, now, idea["direction"], plan),
                    "reason": "Виртуальная лимитная заявка выставлена. Ждём прохода цены через лимит.",
                })
                self._db.execute("UPDATE signals SET expires_at=? WHERE id=?", (expires, order["id"]))
                return
            side = 1 if order["action"] == "LONG" else -1
            limit, tick = number(order["entry_low"]), number(order["price_step"])
            first = (order["limit_posted_at"]//1000+1)*1000
            until = min(now, order["expires_at"]-1, session["ends_at"]-1)
            expected = first+999
            for quote in self.market.level_tape.quotes(symbol, first, until):
                bid, ask, mid = self._quote_values(quote)
                if quote["ts"] != expected or (ask-bid)/mid > Decimal("0.0015"):
                    raise ValueError("Лимит отменён после разрыва ленты или расширения спреда")
                expected += 1000
                if not level_hold.traded_through(quote, limit, tick, side):
                    continue
                filled_at = quote["ts"]
                funding = quote.get("next_funding_at_ms")
                if not funding or funding <= filled_at+60_000:
                    raise ValueError("Вход отменён перед фандингом")
                deadline = min(filled_at+self.trade_horizon_seconds*1000, funding-60_000,
                               self._level_day_end(filled_at))
                self.paper._check_funds(number(order["reserved_usdt"]), order["id"])
                trade_id = str(uuid5(NAMESPACE_URL, f"paper:{order['id']}"))
                self._open_trade(trade_id, session["id"], symbol, order["action"], filled_at, limit,
                                 number(order["quantity"]), order["leverage"], order["stop_loss"], order["take_profit"],
                                 quote, signal_id=order["id"], signal_context={**order, "level_deadline": int(deadline)})
                self._db.execute("UPDATE signals SET status='CONFIRMED' WHERE id=?", (order["id"],))
                self._log("INFO", f"Исполнена виртуальная лимитная заявка {symbol}", session["id"])
                return
            if expected < until:
                raise ValueError("Лимит отменён после разрыва ленты")
        except ValueError as exc:
            self._store_signal_plan(order, {"cancellation_reason": str(exc)})
            self._db.execute("UPDATE signals SET status='CANCELLED' WHERE id=?", (order["id"],))

    def _scan_continuously(self, session: dict, now: int) -> None:
        session_id = session["id"]
        active = {row["symbol"] for row in self._db.execute(
            "SELECT symbol FROM signals WHERE session_id=? AND status='ACTIVE'", (session_id,))}
        snapshots = {}
        timeframes = getattr(self.provider, "timeframes", None)
        for symbol in SYMBOLS:
            if symbol in active:
                continue
            if timeframes:
                snapshot = self.market.price_action_snapshot(symbol, timeframes)
                windows = snapshot["price_action_bars"].values()
            else:
                snapshot = self.market.strategy_snapshot(symbol, self.provider.window_size)
                windows = (snapshot["strategy_bars"],)
            snapshot["fresh"] = self._fresh_snapshot(snapshot, now)
            key = (snapshot["ts"], snapshot["exchange_ts"], snapshot["fresh"],
                   snapshot["bid"], snapshot["ask"],
                   tuple(tuple(bar["time"] for bar in window) for window in windows))
            if self._last_observation.get(symbol) != key:
                self._last_observation[symbol] = key
                snapshots[symbol] = snapshot
        if not snapshots:
            return

        try:
            decisions = self.provider.decide(snapshots)
        except Exception as exc:
            if self._provider_error is None:
                self._log("ERROR", f"Ошибка правил анализа ({type(exc).__name__})", session_id)
            self._provider_error = "Ошибка правил анализа"
            self._last_observation.clear()
            return

        self._provider_error = None
        pending = PendingCycle(session_id, 0, now, now, snapshots, Future())
        updates = {}
        for symbol, decision in decisions.items():
            if decision.setup_key:
                if self._db.execute(
                    "SELECT 1 FROM trades WHERE symbol=? AND "
                    "json_extract(details,'$.source')=? AND json_extract(details,'$.setup_key')=? LIMIT 1",
                    (symbol, self._source, decision.setup_key),
                ).fetchone():
                    continue
                if timeframes and self._db.execute(
                    "SELECT 1 FROM signals WHERE session_id=? AND symbol=? AND action!='WAIT' "
                    "AND json_extract(details,'$.setup_key')=? LIMIT 1", (session_id, symbol, decision.setup_key),
                ).fetchone():
                    continue
                previous = self._db.execute(
                    "SELECT details FROM signals WHERE session_id=? AND symbol=? AND action!='WAIT' "
                    "ORDER BY cycle_no DESC LIMIT 1", (session_id, symbol)).fetchone()
                if previous:
                    prior = json.loads(previous["details"])
                    if prior.get("setup_key") == decision.setup_key and not prior.get("capital_changed"):
                        continue
            fields = self._evaluate(session, symbol, pending, decision, now)
            if fields["action"] == "WAIT":
                previous = self._db.execute(
                    "SELECT action,details FROM signals WHERE session_id=? AND symbol=? ORDER BY cycle_no DESC LIMIT 1",
                    (session_id, symbol)).fetchone()
                if previous and previous["action"] == "WAIT":
                    prior_wait = json.loads(previous["details"])
                    if (prior_wait.get("reason") == fields["reason"]
                            and prior_wait.get("setup_key") == fields.get("setup_key")
                            and ((prior_wait.get("knowledge_context") or {}).get("waiting_setups")
                                 == (fields.get("knowledge_context") or {}).get("waiting_setups"))):
                        continue
            updates[symbol] = fields
        if updates:
            previous_number = self._db.execute("SELECT MAX(cycle_no) FROM signals WHERE session_id=?",
                                               (session_id,)).fetchone()[0] or 0
            pending.number = max(previous_number, session["cycle_count"]) + 1
            self._db.execute("UPDATE sessions SET next_cycle_at=?,cycle_count=cycle_count+1 WHERE id=?",
                             (now, session_id))
            for symbol, fields in updates.items():
                self._save_signal(pending, symbol, fields, now, max(0, self._clock() - now))

    def _start_cycle(self, session: dict, now: int) -> None:
        cadence = CYCLE_SECONDS * 1000
        number = (now - session["started_at"]) // cadence + 1
        scheduled_at = session["started_at"] + (number - 1) * cadence
        missed = max(0, (scheduled_at - session["next_cycle_at"]) // cadence)
        self._db.execute(
            "UPDATE sessions SET next_cycle_at=?, cycle_count=cycle_count+1 WHERE id=?",
            (scheduled_at + cadence, session["id"]),
        )
        if missed:
            self._log("WARN", f"Пропущено циклов: {missed}", session["id"])
        snapshots = {symbol: self._snapshot(symbol, for_decision=True) for symbol in SYMBOLS}
        future = Future()
        self._pending = PendingCycle(session["id"], number, scheduled_at, now, snapshots, future)
        if now >= self._pending.deadline_at:
            self._complete_with_wait(self._pending, now, "Цикл начался после допустимого срока", "TIMEOUT")
        elif self.provider is None:
            self._complete_with_wait(self._pending, now, "Источник решений ещё не подключён", "PROVIDER_OFFLINE")
        elif self._inflight is not None and not self._inflight.done():
            self._complete_with_wait(self._pending, now, "Источник ещё обрабатывает предыдущий цикл", "PROVIDER_BUSY")
        elif not all(self._fresh_snapshot(snapshot, now) for snapshot in snapshots.values()):
            self._complete_with_wait(self._pending, now, "Поток котировок не готов для пары инструментов", "MARKET_STALE")
        else:
            self._add_decision_state(snapshots, session["id"], now)
            self._inflight = future
            args = (future, json.loads(json.dumps(snapshots)))
            if self._synchronous_provider:
                self._request_decisions(*args)
            else:
                threading.Thread(target=self._request_decisions, args=args, name="terminal-decision", daemon=True).start()

    def _add_decision_state(self, snapshots: dict, session_id: str, now: int) -> None:
        for symbol, snapshot in snapshots.items():
            model = getattr(self.provider, "model_version", None)
            if model:
                history = self._db.execute(
                    "SELECT probability_up,outcome,brier FROM forecasts"
                    " WHERE source=? AND symbol=? AND model_version=? AND prompt_version=? AND knowledge_version=?"
                    " AND brier IS NOT NULL AND target_at<=? ORDER BY target_at DESC LIMIT 60",
                    (self._source, symbol, model, getattr(self.provider, "prompt_version", None),
                     getattr(self.provider, "knowledge_version", ""), now),
                ).fetchall()
                if history:
                    snapshot["forecast_feedback"] = {
                        "count": len(history),
                        "mean_brier": round(sum(row["brier"] for row in history) / len(history), 5),
                        "baseline_brier": 0.25,
                        "mean_predicted_up": round(sum(row["probability_up"] for row in history) / len(history), 4),
                        "actual_up_fraction": round(sum(row["outcome"] == "UP" for row in history) / len(history), 4),
                    }
            previous = self._db.execute(
                "SELECT action, status, created_at, expires_at FROM signals WHERE session_id=? AND symbol=? "
                "ORDER BY cycle_no DESC LIMIT 1", (session_id, symbol),
            ).fetchone()
            if previous:
                expires_at = previous["expires_at"] if previous["status"] == "ACTIVE" else None
                snapshot["previous_signal"] = {
                    "action": previous["action"], "age_s": max(0, (now - previous["created_at"]) // 1000),
                    "valid_for_s": max(0, (expires_at - now) // 1000) if expires_at is not None else 0,
                }
        position = self._db.execute("SELECT symbol, action, opened_at FROM trades WHERE status='OPEN'").fetchone()
        if position:
            snapshots[position["symbol"]]["open_position"] = {
                "action": position["action"], "age_s": max(0, (now - position["opened_at"]) // 1000),
            }

    def _request_decisions(self, future: Future, snapshots: dict) -> None:
        try:
            result = self.provider.decide(snapshots)
        except Exception as exc:
            future.set_exception(exc)
        else:
            future.set_result((self._clock(), result))
        self._wake.set()

    def _poll_cycle(self, session: dict, now: int) -> None:
        pending = self._pending
        if pending is None:
            return
        if now >= pending.deadline_at:
            self._complete_with_wait(pending, now, "Истёк срок анализа в 110 секунд", "TIMEOUT")
            return
        if not pending.future.done():
            return
        self._pending = None
        try:
            finished_at, result = pending.future.result()
            if not isinstance(result, Mapping) or not set(SYMBOLS).issubset(result):
                raise ValueError("Ответ должен содержать оба инструмента")
        except Exception as exc:
            reason = bounded_text(str(exc), 200) if isinstance(exc, ProviderError) else ""
            self._complete_with_wait(pending, now, reason or "Источник решений вернул ошибку",
                                     "PROVIDER_ERROR", type(exc).__name__)
            return
        self._provider_error = None
        latency = max(0, finished_at - pending.started_at)
        if latency >= ANALYSIS_TARGET_SECONDS * 1000:
            self._log("WARN", f"Анализ превысил цель в 60 секунд ({latency} мс)", session["id"])
        for symbol in SYMBOLS:
            fields = self._evaluate(session, symbol, pending, result[symbol], now)
            self._save_signal(pending, symbol, fields, now, latency)

    def _complete_with_wait(self, pending: PendingCycle, now: int, reason: str, flag: str, error: str = "") -> None:
        self._pending = None
        if flag != "MARKET_STALE":
            self._provider_error = reason
        self._log("WARN", f"{reason} ({error or flag})", pending.session_id)
        latency = max(0, now - pending.started_at)
        for symbol in SYMBOLS:
            self._save_signal(pending, symbol, self._wait(reason, flag), now, latency)

    @staticmethod
    def _wait(reason: str, *flags: str) -> dict:
        return {"action": "WAIT", "reason": reason, "risk_flags": list(flags)}

    def _save_signal(self, pending: PendingCycle, symbol: str, fields: dict, now: int, latency: int) -> None:
        signal_id = str(uuid5(NAMESPACE_URL, f"{pending.session_id}:{pending.number}:{symbol}"))
        action = fields.pop("action")
        expires_at = fields.pop("expires_at", None)
        body = {
            "entry_low": None, "entry_high": None, "stop_loss": None, "take_profit": None,
            "horizon_seconds": self.trade_horizon_seconds, "leverage": self.leverage, "provider": self._provider_name,
            "market": "linear", "model_version": "", "knowledge_version": "", "prompt_version": None,
            "snapshot": {k: v for k, v in pending.snapshots[symbol].items() if k != "price_action_bars"},
            "latency_ms": latency,
            "cycle_started_at": pending.started_at, "snapshot_id": signal_id,
            "invalidation": "", "evidence": [], **fields,
        }
        self._db.execute(
            "INSERT OR IGNORE INTO signals(id,session_id,symbol,cycle_no,action,status,created_at,expires_at,details) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (signal_id, pending.session_id, symbol, pending.number, action,
                                           "WAIT" if action == "WAIT" else "ACTIVE", now, expires_at, encode(body)),
        )
        if prediction := fields.get("forecast"):
            self._db.execute(
                "INSERT OR IGNORE INTO forecasts(signal_id,source,symbol,model_version,prompt_version,knowledge_version,"
                "probability_up,probability_down,expected_return_bps,reference_mid,observed_at,target_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (signal_id, self._source, symbol, body["model_version"], body["prompt_version"], body["knowledge_version"],
                 prediction["probability_up"], prediction["probability_down"], prediction["expected_return_bps"],
                 prediction["reference_mid"], prediction["observed_at"], prediction["target_at"]),
            )

    def _settle_forecasts(self, now: int) -> None:
        pending = self._db.execute(
            "SELECT * FROM forecasts WHERE outcome IS NULL AND target_at<=? ORDER BY target_at",
            (now - forecast.QUOTE_WINDOW_MS - MAX_QUOTE_AGE_MS,),
        ).fetchall()
        for item in pending:
            target = item["target_at"]
            cutoff = target + forecast.QUOTE_WINDOW_MS
            first = None
            if item["source"] == self._source:
                first = next(self._quotes_between(item["symbol"], target, cutoff, cutoff + MAX_QUOTE_AGE_MS,
                                                 since_received=target), None)
            if first is None:
                self._db.execute("UPDATE forecasts SET outcome='NO_QUOTE' WHERE signal_id=?", (item["signal_id"],))
                continue
            ts, _, _, bid, ask = first
            midpoint = (bid + ask) / 2
            outcome, score = forecast.grade(item["probability_up"], number(item["reference_mid"]), midpoint)
            self._db.execute(
                "UPDATE forecasts SET outcome=?,outcome_at=?,outcome_mid=?,brier=? WHERE signal_id=?",
                (outcome, ts, str(midpoint), score, item["signal_id"]),
            )

    def _parse_decision(self, value: Any) -> Decision:
        if isinstance(value, Decision):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("Ответ не содержит решение")
        return Decision(**{field: value[field] for field in Decision.__dataclass_fields__ if field in value})

    def _evaluate(self, session: dict, symbol: str, pending: PendingCycle, raw: Any, now: int) -> dict:
        metadata = {}
        try:
            decision = self._parse_decision(raw)
            metadata = self._decision_metadata(decision)
            reason = bounded_text(decision.reason, 1200)
            if decision.action not in ("WAIT", "LONG", "SHORT") or not reason:
                raise ValueError("Отсутствует допустимое действие или обоснование")
            initial = pending.snapshots[symbol]
            has_forecast = decision.probability_up is not None
            if has_forecast:
                prediction = forecast.probabilities(decision.probability_up, decision.probability_down,
                                                    decision.expected_return_bps)
                _, _, initial_mid = self._quote_values(initial)
                captured_at = initial.get("snapshot_at_ms")
                observed_at = captured_at if type(captured_at) is int and pending.started_at <= captured_at <= now else pending.started_at
                metadata["forecast"] = {
                    **prediction, "reference_mid": str(initial_mid),
                    "observed_at": observed_at, "target_at": observed_at + forecast.HORIZON_SECONDS * 1000,
                    "model_direction": decision.action,
                }
                metadata["forecast_reason"] = reason
            if decision.action != "WAIT" and decision.facts_valid is not True:
                return {**self._wait("Числа в ответе модели не совпали с исходным снимком", "FACTS_UNVERIFIED"), **metadata}
            if decision.action != "WAIT" and decision.evidence_valid is not True:
                return {**self._wait("Модель указала неприменимые карточки", "EVIDENCE_UNVERIFIED"), **metadata}
            if decision.action == "WAIT":
                return {**self._wait(reason), **metadata}
            if getattr(self.provider, "execution_profile", None) == SERCRYPTO_PROFILE:
                metadata["execution_profile"] = SERCRYPTO_PROFILE
                quote = self.execution_snapshot(symbol, SERCRYPTO_PROFILE)
                self._check_limits(session["id"], now, sercrypto=True)
                self._check_funding_window(quote, now)
                fields = self._sercrypto_plan(symbol, metadata, quote, now)
                expires = min(decision.knowledge_context["signal_at_ms"]+ENTRY_WINDOW_MS, session["ends_at"])
                return {**metadata, **fields, "action": "LONG", "reason": reason, "risk_flags": [],
                        "setup_key": decision.setup_key, "invalidation": decision.invalidation, "expires_at": expires,
                        "invalidation_price": decision.invalidation_price}
            quote = self._snapshot(symbol)
            if not self._fresh_snapshot(quote, now) or not self._fresh_snapshot(initial, pending.started_at):
                return {**self._wait("Котировка устарела до публикации", "MARKET_STALE"), **metadata}
            setup_key = bounded_text(decision.setup_key, 180) if self.continuous else ""
            ema_context = (decision.knowledge_context if setup_key
                           and getattr(self.provider, "execution_profile", None) == EMA_CHART_PROFILE else None)
            if ema_context is not None:
                metadata["execution_profile"] = EMA_CHART_PROFILE
            structural_stop = price(decision.stop_loss) if setup_key else None
            if setup_key:
                invalidation_price = price(decision.invalidation_price)
                self._check_setup_boundary(decision.action, invalidation_price, quote)
                self._check_structural_entry(decision.action, decision.knowledge_context, quote)
                metadata.update(setup_key=setup_key, invalidation_price=as_json_number(invalidation_price))
            if getattr(self.provider, "timeframes", None):
                self._check_funding_window(quote, now)
            planned = bool(setup_key) or has_forecast or all(level is None for level in
                                          (decision.entry_low, decision.entry_high, decision.stop_loss, decision.take_profit))
            if planned:
                self._check_entry_drift(initial, quote)
                low, high, stop, target = self._plan_levels(decision.action, quote, structural_stop,
                                                           ema_chart=ema_context is not None)
            else:
                low, high = price(decision.entry_low), price(decision.entry_high)
                stop, target = price(decision.stop_loss), price(decision.take_profit)
            target, (entry, estimated_loss, reward_risk, quantity, reserved) = self._validate_with_target(
                symbol, decision.action, low, high, stop, target, quote, ema_context=ema_context)
            self._check_limits(session["id"], now)
        except (ValueError, TypeError, InvalidOperation) as exc:
            return {**self._wait(f"Проверка сигнала: {exc}", "RISK_REJECTED"), **metadata}
        previous = None
        if not has_forecast and not self.continuous:
            previous = self._db.execute(
                "SELECT * FROM signals WHERE session_id=? AND symbol=? AND action!='WAIT' "
                "ORDER BY cycle_no DESC LIMIT 1", (session["id"], symbol),
            ).fetchone()
        if previous and now - previous["created_at"] < CYCLE_SECONDS * 2000:
            prior = record(previous)
            if prior["action"] != decision.action:
                return {**self._wait("Противоречие с недавним направлением", "SIGNAL_CONFLICT"), **metadata}
            if all(abs(number(prior[key]) - candidate) / entry <= Decimal("0.0002")
                   for key, candidate in (("entry_low", low), ("entry_high", high),
                                          ("stop_loss", stop), ("take_profit", target))):
                return {**self._wait("Параметры недавнего сигнала практически не изменились", "DUPLICATE"), **metadata}
        fields = {
            "action": decision.action, "reason": reason, "risk_flags": [],
            "entry_low": as_json_number(low), "entry_high": as_json_number(high),
            "stop_loss": as_json_number(stop), "take_profit": as_json_number(target),
            "invalidation": bounded_text(decision.invalidation, 600) or
                            "Истёк срок сигнала, котировка устарела или движение цены превысило допуск",
            "python_plan": planned,
            "allowed_risk": float(self._signal_risk_cap(ema_context is not None)), "risk_usdt": as_json_number(estimated_loss),
            "reward_risk": as_json_number(reward_risk),
            "cost_preview": self._cost_preview(1 if decision.action == "LONG" else -1, entry, stop, target,
                                               quantity, quote),
            **self._capital_plan(entry, quantity, reserved),
            "expires_at": min(session["ends_at"], now + self.risk.signal_ttl_seconds * 1000),
            **metadata,
        }
        if ema_context is not None:
            fields["expires_at"] = min(fields["expires_at"], ema_context["signal_at_ms"]+45_000)
        if self.signal_grader is not None and setup_key:
            grade = self._grade_signal(symbol, fields, quote)
            fields["entry_grade"] = grade
            if not grade["accepted"]:
                return {**metadata, **self._wait(grade["reason"], "GRADE_REJECTED"), "entry_grade": grade}
        return fields

    def _grade_signal(self, symbol, fields, quote):
        bid, ask, mid = self._quote_values(quote)
        return self.signal_grader(symbol, {**fields, "live_spread_bps": float((ask - bid) / mid * 10_000)})

    def _sercrypto_plan(self, symbol, details, quote, now):
        if getattr(self.provider, "execution_profile", None) != SERCRYPTO_PROFILE:
            raise ValueError("Профиль SerCrypto не выбран")
        if not self._fresh_snapshot(quote, now):
            raise ValueError("Нужна свежая котировка для плана SerCrypto")
        setup = details["knowledge_context"]["setup"]
        if setup["symbol"] != symbol:
            raise ValueError("Контракт плана SerCrypto не совпадает с сигналом")
        equity = self.paper.available()
        plan = self.provider.plan(setup, quote, equity, self.leverage)
        reserved = (number(plan.entry)*(1/Decimal(self.leverage)+number(self.provider.rules.fee_rate))
                    +number(plan.target)*number(self.provider.rules.fee_rate))*number(plan.quantity)
        return {"entry_low": plan.entry, "entry_high": plan.entry, "stop_loss": plan.stop, "take_profit": plan.target,
                "quantity": plan.quantity, "risk_usdt": plan.risk, "reward_risk": plan.projected_win/plan.risk,
                "cost_preview": self._cost_preview(1, *map(number, (plan.entry, plan.stop, plan.target, plan.quantity)),
                                                   quote, fee_rate=number(self.provider.rules.fee_rate),
                                                   slippage=number(self.provider.rules.slippage_bps)/10000),
                "allowed_risk": as_json_number(equity*number(self.provider.rules.risk_fraction)),
                **self._capital_plan(number(plan.entry), number(plan.quantity), reserved)}

    def sercrypto_manual_plan(self, signal_id):
        """Read the current public-quote plan for manual order entry on Bybit."""
        with self._lock:
            signal = self.signal(signal_id)
            now = self._clock()
            if self._source != "bybit" or signal.get("execution_profile") != SERCRYPTO_PROFILE:
                raise ValueError("Нужен сигнал SerCrypto в режиме Bybit.")
            if signal["status"] != "ACTIVE" or now >= signal["expires_at"]:
                raise ValueError(signal.get("cancellation_reason") or "Окно входа по сигналу закрыто.")
            session = self._active_session()
            if not session or session["id"] != signal["session_id"] or session["status"] != "RUNNING":
                raise ValueError("Нет активной сессии для этого сигнала.")
            if now + self.trade_horizon_seconds*1000 > session["ends_at"]:
                raise ValueError("До конца сессии осталось меньше максимального времени сделки.")
            symbol = signal["symbol"]
            quote = self.execution_snapshot(symbol, SERCRYPTO_PROFILE)
            self._check_limits(session["id"], now, sercrypto=True)
            fields = self._sercrypto_plan(symbol, signal, quote, now)
            self._check_funding_window(quote, now)
            return {**fields, **self.provider.order_values(symbol, fields), "symbol": symbol,
                    "quote_at": quote["ts"], "expires_at": signal["expires_at"], "server_ts": now,
                    "holding_minutes": self.trade_horizon_seconds//60}

    def _validate_with_target(self, symbol, action, low, high, stop, target, quote, *, ema_context=None):
        ema_chart = ema_context is not None
        plan = self._validate_levels(symbol, action, low, high, stop, target, quote, ema_chart=ema_chart)
        if not (self.risk.min_target_usdt or self.risk.min_target_cost_multiple):
            if ema_chart:
                self._check_ema_target_room(action, target, quote, ema_context)
            return target, plan
        size = plan[3]
        direction = 1 if action == "LONG" else -1
        worst = high if direction > 0 else low
        bid, ask, midpoint = self._quote_values(quote)
        costs = worst * size * self._quote_cost_rate(bid, ask, midpoint)
        net_goal = max(self.risk.min_target_usdt, costs * self.risk.min_target_cost_multiple)
        fee, slip = self.risk.fee_rate, self.risk.slippage_rate
        exit_fill = (net_goal / size + (direction + fee) * worst) / (direction - fee)
        exit_quote = exit_fill / (1 - direction * slip)
        if exit_quote <= 0:
            raise ValueError("Цель в USDT недостижима при доступном объёме")
        tick = Decimal("0.00000001")
        limit = exit_quote.quantize(tick, rounding=ROUND_CEILING if direction > 0 else ROUND_FLOOR)
        updated = max(target, limit) if direction > 0 else min(target, limit)
        if updated != target:
            plan = self._validate_levels(symbol, action, low, high, stop, updated, quote, ema_chart=ema_chart)
        if ema_chart:
            self._check_ema_target_room(action, updated, quote, ema_context)
        return updated, plan

    def _check_ema_target_room(self, action, target, quote, context):
        nearby = context.get("next_opposing_level")
        if nearby is not None:
            direction = 1 if action == "LONG" else -1
            bid, ask, mid = self._quote_values(quote)
            executable = bid if direction > 0 else ask
            if direction*(price(nearby)-target*mid/executable) <= 0:
                raise ValueError("Цель EMA находится за ближайшим встречным уровнем")

    @staticmethod
    def _decision_metadata(decision: Decision) -> dict:
        evidence = decision.evidence
        context = decision.knowledge_context
        if context:
            evidence = (*evidence, *(f"Подтверждено журналом: {FACTORS[factor]}"
                                      for factor in context.get("verified_factors", ()) if factor in FACTORS))
        metadata = {"model_version": bounded_text(decision.model_version, 180),
                "knowledge_version": bounded_text(decision.knowledge_version, 180),
                "prompt_version": decision.prompt_version if type(decision.prompt_version) is int else None,
                "verified_facts": list(decision.verified_facts),
                "evidence": [bounded_text(value, 300) for value in evidence[:8] if bounded_text(value, 300)]
                if isinstance(evidence, (list, tuple)) else []}
        if context:
            metadata["knowledge_context"] = context
        return metadata

    @staticmethod
    def _quote_values(quote: Mapping[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
        bid, ask = price(quote.get("bid")), price(quote.get("ask"))
        if ask < bid:
            raise ValueError("Котировка содержит пересечённый стакан")
        return bid, ask, (bid + ask) / 2

    def _quote_cost_rate(self, bid: Decimal, ask: Decimal, midpoint: Decimal) -> Decimal:
        spread = (ask - bid) / midpoint
        if spread * 10_000 > self.risk.max_spread_bps:
            raise ValueError("Спред выше установленного порога")
        return 2 * (self.risk.fee_rate + self.risk.slippage_rate) + spread

    def _check_entry_drift(self, original: dict, current: dict) -> None:
        initial_mid = self._quote_values(original)[2]
        current_mid = self._quote_values(current)[2]
        if abs(current_mid - initial_mid) / initial_mid > MAX_ENTRY_DRIFT:
            limit = str(MAX_ENTRY_DRIFT * 100).rstrip("0").replace(".", ",")
            raise ValueError(f"Цена ушла более чем на {limit}% от исходного снимка")

    def _plan_levels(self, action: str, quote: dict,
                     structural_stop: Decimal | None = None, *,
                     ema_chart: bool = False) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        bid, ask, midpoint = self._quote_values(quote)
        direction = 1 if action == "LONG" else -1
        anchor = (ask if direction > 0 else bid) * (1 + direction * self.risk.slippage_rate)
        tick = Decimal("0.00000001")
        band = min(ENTRY_BAND, Decimal("0.0001")) if ema_chart else ENTRY_BAND
        if structural_stop is not None:
            distance = direction * (anchor - structural_stop)
            if distance < 3 * tick:
                raise ValueError("Стоп по структуре слишком близок к цене исполнения")
            band = min(band, distance / (3 * anchor))
        low = (anchor * (1 - band)).quantize(tick, rounding=ROUND_FLOOR)
        high = (anchor * (1 + band)).quantize(tick, rounding=ROUND_CEILING)
        if structural_stop is None:
            stop = (anchor * (1 - direction * STOP_DISTANCE)).quantize(tick)
        else:
            stop = structural_stop.quantize(tick, rounding=ROUND_FLOOR if direction > 0 else ROUND_CEILING)
            if not (stop < low if direction > 0 else stop > high):
                raise ValueError("Стоп по структуре слишком близок к зоне входа")
        worst_entry = high if direction > 0 else low
        cost = worst_entry * self._quote_cost_rate(bid, ask, midpoint)
        if ema_chart:
            fee, slip = self.risk.fee_rate, self.risk.slippage_rate
            flat_exit = (bid if direction > 0 else ask)*(1-direction*slip)
            round_trip = -self._net_per_unit(direction, anchor, flat_exit)
            exit_fill = (2*round_trip+(direction+fee)*anchor)/(direction-fee)
            raw_target = exit_fill/(1-direction*slip)
        else:
            risk = direction * (worst_entry - stop) + cost
            raw_target = worst_entry + direction * (risk * self.risk.min_net_reward_risk + cost)
        target = raw_target.quantize(tick, rounding=ROUND_CEILING if direction > 0 else ROUND_FLOOR)
        return low, high, stop, target + direction * tick

    def _signal_risk_cap(self, ema_chart):
        return min(self.risk.max_trade_loss, EMA_CHART_RISK_USDT) if ema_chart else self.risk.max_trade_loss

    def _net_per_unit(self, direction, entry, exit_fill):
        return direction*(exit_fill-entry)-self.risk.fee_rate*(entry+exit_fill)

    def _validate_levels(self, symbol: str, action: str, low: Decimal, high: Decimal, stop: Decimal,
                         target: Decimal, quote: dict, *, ema_chart=False):
        bid, ask, midpoint = self._quote_values(quote)
        direction = 1 if action == "LONG" else -1
        round_trip_rate = self._quote_cost_rate(bid, ask, midpoint)
        entry = (ask if direction > 0 else bid) * (1 + direction * self.risk.slippage_rate)
        if not low <= entry <= high:
            raise ValueError("Текущая цена исполнения вне зоны входа")
        if not (stop < low <= high < target if direction > 0 else target < low <= high < stop):
            raise ValueError("Уровни SL/TP не соответствуют направлению и диапазону входа")
        if not (stop < bid < target if direction > 0 else target < ask < stop):
            raise ValueError("Текущая котировка уже достигла SL/TP")
        worst_entry = high if direction > 0 else low
        if ema_chart:
            fill_factor = 1-direction*self.risk.slippage_rate
            reward = self._net_per_unit(direction, worst_entry, target*fill_factor)
            risk = -self._net_per_unit(direction, worst_entry, stop*fill_factor)
        else:
            reward = direction * (target - worst_entry) - worst_entry * round_trip_rate
            risk = direction * (worst_entry - stop) + worst_entry * round_trip_rate
        reward_risk = reward / risk
        if reward <= 0 or (not ema_chart and reward_risk < self.risk.min_net_reward_risk):
            raise ValueError("Цель недостаточна с учётом риска и издержек")
        max_loss = self._signal_risk_cap(ema_chart)
        quantity, reserved = self._planned_size(symbol, action, entry, high, worst_entry, risk, stop, max_loss=max_loss)
        estimated_loss = risk * (quantity if self.capital is not None else self.risk.quote_notional / worst_entry)
        if estimated_loss > max_loss:
            raise ValueError("Расчётный убыток превышает лимит сделки")
        return entry, estimated_loss, reward_risk, quantity, reserved

    def _capital_plan(self, entry, quantity, reserved, *, leverage=None):
        leverage = self.leverage if leverage is None else leverage
        return {"quantity": as_json_number(quantity), "notional_usdt": as_json_number(entry * quantity),
                "margin_usdt": as_json_number(entry * quantity / leverage),
                "reserved_usdt": as_json_number(reserved), "leverage": leverage}

    def _planned_size(self, symbol, action, entry, high, worst_entry, unit_risk, stop, *, max_loss=None):
        if self.capital is None:
            notional = self.risk.quote_notional
            return notional / entry, self.paper._capital_required(notional, self.leverage, action)
        funds = self.paper.available()
        if funds <= 0:
            raise ValueError("Недостаточно свободных виртуальных USDT")
        per_unit = self.paper._capital_required(high, self.leverage, action)
        quantity = min(funds/per_unit, (self.risk.max_trade_loss if max_loss is None else max_loss)/unit_risk)
        if self._notional_cap is not None:
            quantity = min(quantity, self._notional_cap / high)
        lot = self.instrument_lot(symbol)
        if lot:
            quantity = lot.bound(quantity, high, self.leverage)
            lot.validate(quantity, entry, self.leverage)
            side = 1 if action == "LONG" else -1
            liq = liquidation_level(worst_entry, quantity, self.leverage, side, lot)
            if liq is not None and side * (stop - liq) <= 0:
                raise ValueError("Стоп расположен за расчётным уровнем ликвидации")
        if as_json_number(quantity) <= 0:
            raise ValueError("Недостаточно свободных виртуальных USDT")
        return quantity, quantity * per_unit

    def _check_limits(self, session_id: str, now: int, *, sercrypto=False) -> None:
        if self.entry_until_ms is not None and now >= self.entry_until_ms:
            raise ValueError("Время новых входов завершено")
        if self.trade_limit is not None and self._db.execute(
            "SELECT COUNT(*) FROM trades"
        ).fetchone()[0] >= self.trade_limit:
            raise ValueError("Достигнут лимит виртуальных входов")
        if self._db.execute("SELECT 1 FROM trades WHERE status='OPEN' LIMIT 1").fetchone():
            raise ValueError("Уже открыта виртуальная позиция")
        if self.risk.cooldown_seconds or self.risk.max_equity_drawdown:
            rows = self._db.execute(
                "SELECT closed_at,json_extract(details,'$.pnl_net') AS net FROM trades WHERE status='CLOSED' "
                "AND rowid>? AND json_extract(details,'$.source')=? ORDER BY closed_at,rowid",
                (self.capital_after_trade, self._source),
            ).fetchall()
            if rows and now - rows[-1]["closed_at"] < self.risk.cooldown_seconds * 1000:
                raise ValueError("Пауза после закрытия предыдущей сделки")
            if self.risk.max_equity_drawdown:
                equity = peak = Decimal(0)
                for row in rows:
                    if row["net"] is not None:
                        equity += number(row["net"])
                        peak = max(peak, equity)
                if peak - equity >= self.risk.max_equity_drawdown:
                    raise ValueError("Достигнут лимит просадки капитала")
        if self.capital is None and not sercrypto:
            self.paper._check_funds(self.paper._capital_required(self.risk.quote_notional, self.leverage))
        day_start = now // 86_400_000 * 86_400_000
        rows = self._db.execute(
            "SELECT session_id, closed_at, json_extract(details,'$.pnl_net') AS net FROM trades WHERE status='CLOSED' "
            "AND (session_id=? OR closed_at>=?) AND json_extract(details,'$.source')=? "
            "ORDER BY closed_at DESC, rowid DESC", (session_id, day_start, self._source),
        ).fetchall()
        daily = session = Decimal(0)
        streak = 0
        for row in rows:
            net = row["net"]
            if net is None:
                continue
            net = number(net)
            if row["closed_at"] >= day_start:
                daily += net
            if row["session_id"] == session_id:
                session += net
        for row in rows:
            if row["session_id"] != session_id:
                continue
            net = row["net"]
            if net is None or number(net) >= 0:
                break
            streak += 1
        if daily <= -self.risk.max_daily_loss:
            raise ValueError("Достигнут дневной лимит убытков (UTC)")
        if session <= -self.risk.max_session_loss or streak >= self.risk.max_consecutive_losses:
            raise ValueError("Достигнут лимит убытков сессии")

    def _revalidate_active_signals(self, session_id: str, now: int) -> None:
        rows = self._db.execute("SELECT * FROM signals WHERE session_id=? AND status='ACTIVE'", (session_id,)).fetchall()
        for row in rows:
            signal = record(row)
            quote = self.execution_snapshot(signal["symbol"], signal.get("execution_profile"))
            fresh = self._fresh_snapshot(quote, now)
            if not fresh and signal.get("execution_profile") == SERCRYPTO_PROFILE:
                continue
            try:
                if not fresh:
                    raise ValueError("Нет актуальной котировки")
                self._refresh_signal_plan(signal, quote)
            except ValueError as exc:
                details = json.loads(row["details"])
                details["cancellation_reason"] = str(exc)
                self._db.execute("UPDATE signals SET status='CANCELLED',details=? WHERE id=?",
                                 (encode(details), signal["id"]))

    def _refresh_signal_plan(self, signal: dict, quote: dict, *, allow_reprice: bool = True):
        if signal.get("execution_profile") == SERCRYPTO_PROFILE:
            updates = self._sercrypto_plan(signal["symbol"], signal, quote, self._clock())
            self._store_signal_plan(signal, updates)
            return number(updates["entry_low"]), number(updates["quantity"])
        action = signal["action"]
        initial = signal["snapshot"]
        ema_context = signal.get("knowledge_context") if signal.get("execution_profile") == EMA_CHART_PROFILE else None
        invalidation = signal.get("invalidation_price")
        if invalidation is not None:
            self._check_setup_boundary(action, price(invalidation), quote)
            self._check_structural_entry(action, signal.get("knowledge_context"), quote)
        if signal.get("python_plan"):
            self._check_entry_drift(initial, quote)
        keys = ("entry_low", "entry_high", "stop_loss", "take_profit")
        try:
            levels = tuple(number(signal[key]) for key in keys)
            target, plan = self._validate_with_target(signal["symbol"], action, *levels, quote, ema_context=ema_context)
        except ValueError:
            if not signal.get("python_plan") or not allow_reprice:
                raise
            stop = price(signal["stop_loss"]) if invalidation is not None else None
            levels = self._plan_levels(action, quote, stop, ema_chart=ema_context is not None)
            target, plan = self._validate_with_target(signal["symbol"], action, *levels, quote, ema_context=ema_context)
        levels = (*levels[:3], target)
        entry, loss, ratio, quantity, reserved = plan
        updates = {**{key: as_json_number(level) for key, level in zip(keys, levels)},
                   "risk_usdt": as_json_number(loss), "reward_risk": as_json_number(ratio),
                   "cost_preview": self._cost_preview(1 if action == "LONG" else -1, entry, levels[2], target,
                                                      quantity, quote),
                   **self._capital_plan(entry, quantity, reserved)}
        self._store_signal_plan(signal, updates)
        return entry, quantity

    def _store_signal_plan(self, signal, updates):
        if any(signal.get(key) != value for key, value in updates.items()):
            row = self._db.execute("SELECT details FROM signals WHERE id=?", (signal["id"],)).fetchone()
            self._db.execute("UPDATE signals SET details=? WHERE id=?",
                             (encode({**json.loads(row["details"]), **updates}), signal["id"]))
            signal.update(updates)

    def _check_setup_boundary(self, action: str, boundary: Decimal, quote: dict) -> None:
        bid, ask, _ = self._quote_values(quote)
        if (bid <= boundary if action == "LONG" else ask >= boundary):
            raise ValueError("Котировка вернулась за уровень подтверждения")

    def _check_structural_entry(self, action, context, quote):
        if not context or context.get("entry_tolerance") is None:
            return
        bid, ask, _ = self._quote_values(quote)
        entry = ask if action == "LONG" else bid
        if abs(entry - number(context["entry_reference"])) > number(context["entry_tolerance"]):
            raise ValueError("Цена ушла из зоны подтверждения сценария")

    def _check_funding_window(self, quote, now):
        if self.avoid_funding:
            funding_at = quote.get("next_funding_at_ms")
            until = now + self.trade_horizon_seconds * 1000 + TIMED_EXIT_TOLERANCE_MS
            if not funding_at or funding_at <= until:
                raise ValueError("Окно сделки пересекает фандинг или время фандинга неизвестно")

    def confirm_entry(self, signal_id: str, price: Any = None) -> dict:
        manual_price = number(price) if price is not None else None
        if manual_price is not None and manual_price <= 0:
            raise ValueError("Цена должна быть положительной")
        with self._lock, self._db:
            existing = self._db.execute("SELECT * FROM trades WHERE signal_id=?", (signal_id,)).fetchone()
            if existing:
                return record(existing)
            signal = self.signal(signal_id)
            now = self._clock()
            session = self._active_session()
            if not session or session["id"] != signal["session_id"] or session["status"] != "RUNNING" or now >= session["ends_at"]:
                raise ValueError("Сессия больше не допускает подтверждение входа")
            if signal["status"] != "ACTIVE" or now >= signal["expires_at"]:
                raise ValueError("Сигнал уже недействителен")
            if signal.get("execution_profile") == level_hold.PROFILE:
                if manual_price is not None:
                    raise ValueError("Цену пассивной заявки определяет стакан Bybit")
                if not signal.get("limit_state"):
                    self._check_level_limits(session, now)
                    self._recheck_level_plan(signal, now)
                    self._store_signal_plan(signal, {
                        "confirmed_at": now, "limit_state": "QUEUED",
                        "reason": "Вход подтверждён. Ждём время выставления лимитной заявки.",
                    })
                    self._advance_level_order(session, now)
                return self.signal(signal_id)
            sercrypto = signal.get("execution_profile") == SERCRYPTO_PROFILE
            quote = self.execution_snapshot(signal["symbol"], signal.get("execution_profile"))
            if not self._fresh_snapshot(quote, now):
                raise ValueError("Нет актуальной котировки для подтверждения")
            self._check_funding_window(quote, now)
            if sercrypto and now+self.trade_horizon_seconds*1000 > session["ends_at"]:
                raise ValueError("До конца сессии недостаточно времени для плана SerCrypto")
            self._check_limits(session["id"], now, sercrypto=sercrypto)
            calculated, quantity = self._refresh_signal_plan(signal, quote, allow_reprice=manual_price is None)
            if self.signal_grader is not None and signal.get("setup_key"):
                grade = self._grade_signal(signal["symbol"], signal, quote)
                if not grade["accepted"]:
                    raise ValueError(grade["reason"])
                signal["entry_grade"] = grade
            low, high = number(signal["entry_low"]), number(signal["entry_high"])
            action = signal["action"]
            entry = calculated if manual_price is None else manual_price
            if not low <= entry <= high:
                raise ValueError("Введённая цена вне допустимой зоны входа")
            if self.capital is None:
                quantity = self.risk.quote_notional / entry
            elif not sercrypto and (lot := self.instrument_lot(signal["symbol"])) is not None:
                lot.validate(quantity, entry, self.leverage)
            required = (number(signal["reserved_usdt"]) if sercrypto
                        else self.paper._capital_required(quantity*entry, self.leverage, action))
            self.paper._check_funds(required)
            trade_id = str(uuid5(NAMESPACE_URL, f"paper:{signal_id}"))
            self._open_trade(trade_id, session["id"], signal["symbol"], action, now, entry,
                             quantity, self.leverage, signal["stop_loss"], signal["take_profit"],
                             quote, signal_id=signal_id, manual_price=manual_price is not None,
                             signal_context=signal)
            self._store_signal_plan(signal, {"confirmed_at": now})
            self._db.execute("UPDATE signals SET status='CONFIRMED' WHERE id=?", (signal_id,))
            self._cancel_active_signals(session["id"], now)
            self._log("INFO", f"Подтверждён виртуальный вход {signal['symbol']}", session["id"])
            return self._trade(trade_id)

    def _open_trade(self, trade_id, session_id, symbol, action, now, entry, size, leverage,
                    stop, target, quote, *, signal_id=None, order_id=None, manual_price=False,
                    signal_context=None):
        bid, ask, midpoint = self._quote_values(quote)
        side = ask if action == "LONG" else bid
        notional = size * entry
        profile = signal_context.get("execution_profile") if signal_context else None
        sercrypto = profile == SERCRYPTO_PROFILE
        passive = profile == level_hold.PROFILE
        fee_rate = (number(self.provider.rules.fee_rate) if sercrypto else
                    level_hold.TAKER if passive else self.risk.fee_rate)
        entry_fee = level_hold.MAKER if passive else fee_rate
        slippage = (number(self.provider.rules.slippage_bps)/10000 if sercrypto else
                    level_hold.SLIPPAGE if passive else self.risk.slippage_rate)
        body = {
            "source": self._source, "mode": "paper", "entry_price": as_json_number(entry),
            "entry_mid": as_json_number(entry if manual_price else midpoint),
            "stop_loss": stop, "take_profit": target, "order_id": order_id,
            "quantity": as_json_number(size), "notional": as_json_number(notional),
            "margin": as_json_number(notional / leverage), "leverage": leverage,
            "exit_price": None, "pnl_gross": None, "pnl_net": None, "close_reason": None,
            "mfe_bps": 0.0, "mae_bps": 0.0,
            "fees": as_json_number(notional * entry_fee), "fee_rate": as_json_number(fee_rate),
            "slippage_rate": as_json_number(slippage),
            "last_quote_at": now, "last_quote_received_at": now - 1, "coverage_gap": False,
            "slippage_cost": 0.0 if manual_price or passive else as_json_number(size * abs(entry - side)),
            "spread_cost": 0.0 if manual_price or passive else as_json_number(size * (ask - bid) / 2),
        }
        if profile:
            body["execution_profile"] = profile
        if sercrypto:
            body["close_fee_reserve"] = as_json_number(size*number(target)*fee_rate)
        elif self.capital is not None:
            direction = 1 if action == "LONG" else -1
            lot = self.instrument_lot(symbol)
            liq = liquidation_level(entry, size, leverage, direction, lot)
            body.update(close_fee_reserve=as_json_number(notional*fee_rate if passive else
                                                        close_fee_reserve(notional, leverage, fee_rate, direction)),
                        liquidation_price=as_json_number(liq) if liq is not None else None)
        if passive:
            body.update(entry_fee_rate=as_json_number(entry_fee), target_fee_rate=as_json_number(level_hold.MAKER),
                        price_step=signal_context["price_step"])
        if signal_context and signal_context.get("knowledge_context"):
            context = signal_context["knowledge_context"]
            body.update(knowledge_context=context, setup_key=signal_context.get("setup_key"),
                        manual_execution=manual_price, decision_reason=signal_context["reason"],
                        entry_quote={"bid": float(bid), "ask": float(ask), "ts": quote.get("ts"),
                                     "exchange_ts": quote.get("exchange_ts"),
                                     "funding_at_ms": quote.get("next_funding_at_ms")})
            protection = (self.protection_profiles.get(context.get("scenario"), "fixed")
                          if not (sercrypto or passive) else "fixed")
            if self.protection_profiles and not (sercrypto or passive):
                body["protection_profile"] = protection
            if protection != "fixed":
                costs = float(self._quote_cost_rate(bid, ask, midpoint) * 10_000)
                risk_bps = signal_context["risk_usdt"] / float(notional) * 10_000
                body["exit_protection"] = protection_settings(
                    protection, 1 if action == "LONG" else -1, context["boundary"], context["typical_range"],
                    costs, float(entry), risk_bps,
                )
                body["protection_state"] = {}
        if signal_context and signal_context.get("risk_usdt") is not None:
            body["reward_risk"] = signal_context["reward_risk"]
            body["risk_usdt"] = signal_context["risk_usdt"]
        if signal_context and signal_context.get("entry_grade"):
            body["entry_grade"] = signal_context["entry_grade"]
        if self.trail_profit_third and not (sercrypto or passive):
            body.update(peak_net=0, round_trip_estimate=float(notional * self._quote_cost_rate(bid, ask, midpoint)))
        horizon = self.trade_horizon_seconds
        if order_id is not None:
            horizon = MAX_HOLD_SECONDS
        elif sercrypto:
            horizon = min(horizon or MAX_HOLD_SECONDS, MAX_HOLD_SECONDS)
        self._db.execute(
            "INSERT INTO trades(id,signal_id,session_id,symbol,action,status,opened_at,deadline_at,details) "
            "VALUES (?,?,?,?,?,'OPEN',?,?,?)",
            (trade_id, signal_id, session_id, symbol, action, now,
             signal_context["level_deadline"] if passive else now + horizon * 1000 if horizon is not None else None,
             encode(body)),
        )

    def _trade(self, trade_id: str) -> dict:
        row = self._db.execute("SELECT * FROM trades WHERE id=?", (trade_id,)).fetchone()
        if not row:
            raise RecordNotFound("Виртуальная сделка не найдена")
        return record(row)

    def close_trade(self, trade_id: str) -> dict:
        with self._lock, self._db:
            now = self._clock()
            self._update_trades(now)
            trade = self._trade(trade_id)
            if trade["status"] == "CLOSED":
                return trade
            if trade.get("order_id"):
                self._close_paper_at_depth(trade, now, trade.get("pending_market_exit", {}).get("reason", "MANUAL"))
                return self._trade(trade_id)
            quote = self.execution_snapshot(trade["symbol"], trade.get("execution_profile"))
            if not self._fresh_snapshot(quote, now):
                raise ValueError("Для закрытия нужна актуальная котировка")
            self._close_with_quote(trade, quote, now, "MANUAL")
            return self._trade(trade_id)

    def _close_paper_at_depth(self, trade, now, reason):
        quote = self._snapshot(trade["symbol"])
        if not self._fresh_snapshot(quote, now):
            raise ValueError("Для закрытия нужна актуальная котировка")
        mark = quote.get("mark_price")
        liquidation = trade.get("liquidation_price")
        if (mark is not None and liquidation is not None
                and (mark <= liquidation if trade["action"] == "LONG" else mark >= liquidation)):
            reason = "LIQUIDATION"
            amounts = self._exit_amounts(trade, quote, liquidation=True)
        else:
            average, quote = self.paper.market_exit(trade, now, quote)
            amounts = self._exit_amounts(trade, quote, market_reference=average)
        if pending := trade.pop("pending_market_exit", None):
            trade["exit_requested_at"] = pending["at"]
        self._close_with_quote(trade, quote, now, reason, amounts=amounts)

    def _timed_order_exit(self, trade, now):
        """Use a full executable book, never the displayed top-of-book profit alone."""
        deadline = trade["deadline_at"]
        due = now >= deadline
        start = trade["opened_at"] + level_hold.PROFIT_EXIT_DELAY_MS
        if not due and now < start:
            return False
        # The scheduler can wake just past the deadline. Keep the latest executable
        # observation from the final seconds, never use a later price retroactively.
        if now <= deadline:
            quote = self._snapshot(trade["symbol"])
            if self._fresh_snapshot(quote, now):
                try:
                    average, quote = self.paper.market_exit(trade, now, quote)
                    amounts = self._exit_amounts(trade, quote, market_reference=average)
                except ValueError:
                    pass
                else:
                    if (not due and min(quote["ts"], quote["book_ts"]) >= start
                            and max(quote["ts"], quote["book_ts"]) <= now and amounts["pnl_net"] > 0):
                        self._close_with_quote(trade, quote, now, "NET_PROFIT_30M", amounts=amounts)
                        return True
                    if (deadline - TIMED_EXIT_TOLERANCE_MS <= min(quote["ts"], quote["book_ts"])
                            and max(quote["ts"], quote["book_ts"]) <= deadline):
                        self._last_depth_exit[trade["id"]] = (quote, amounts)
        if not due:
            return False
        last = self._last_depth_exit.get(trade["id"])
        pending = trade.get("pending_market_exit")
        if last and (not pending or last[0]["book_ts"] >= pending["at"]):
            quote, amounts = last
            if pending:
                trade["exit_requested_at"] = trade.pop("pending_market_exit")["at"]
            self._close_with_quote(trade, quote, deadline, pending["reason"] if pending else "TIME", amounts=amounts)
        else:
            trade.pop("pending_market_exit", None)
            self._close_without_quote(trade, deadline, "NO_QUOTE")
        return True

    def _update_trades(self, now: int) -> None:
        for row in self._db.execute("SELECT * FROM trades WHERE status='OPEN'").fetchall():
            trade = record(row)
            self._advance_trade(trade, now)

    def _quotes_between(self, symbol: str, first: int, until: int, now: int, *, since_received: int | None = None,
                        profile=None):
        if profile == level_hold.PROFILE:
            source = self.market.level_tape
        elif profile == SERCRYPTO_PROFILE and getattr(self.provider, "external_scan", False):
            source = self.provider
        else:
            source = self.market
        history = getattr(source, "quotes", None)
        if history is not None:
            try:
                messages = history(symbol, first, until)
            except (ValueError, RuntimeError, OSError):
                return
        else:
            latest = self._snapshot(symbol)
            messages = [latest] if self._fresh_snapshot(latest, now) else []
        validated = []
        for quote in messages:
            ts = quote.get("ts")
            received = quote.get("received_at", ts)
            if type(ts) is not int or type(received) is not int:
                continue
            if not (first <= ts <= until and received <= now):
                continue
            if since_received is not None and received < since_received:
                continue
            if not -2000 <= received - ts <= MAX_QUOTE_AGE_MS:
                continue
            try:
                bid, ask, _ = self._quote_values(quote)
            except ValueError:
                continue
            validated.append((ts, received, quote, bid, ask))
        yield from sorted(validated, key=lambda item: item[:2])

    def _advance_trade(self, trade: dict, now: int) -> None:
        if trade["source"] != self._source:
            return
        manual = bool(trade.get("order_id"))
        deadline = trade["deadline_at"]
        strict = self.strict_trade_deadline or manual or trade.get("execution_profile") in TIMED_PROFILES
        if pending := trade.get("pending_market_exit"):
            if manual and now >= deadline:
                self._timed_order_exit(trade, now)
                return
            try:
                self._close_paper_at_depth(trade, now, pending["reason"])
            except ValueError:
                pass  # The triggered exit stays pending until there is executable depth.
            return
        stop, target = (number(trade[key]) if trade.get(key) is not None else None for key in ("stop_loss", "take_profit"))
        is_long = trade["action"] == "LONG"
        cursor = (trade.get("last_quote_at", trade["opened_at"]),
                  trade.get("last_quote_received_at", trade["opened_at"] - 1))
        previous = cursor
        gap = trade.get("coverage_gap", False)
        initial_peak = number(trade.get("peak_net", 0))
        trail = trade.get("round_trip_estimate")
        peak = initial_peak
        protection = trade.get("exit_protection")
        liq = trade.get("liquidation_price")
        passive = trade.get("execution_profile") == level_hold.PROFILE
        last_valid = now if deadline is None else (
            deadline if strict else deadline + TIMED_EXIT_TOLERANCE_MS
        )
        for ts, received, quote, bid, ask in self._quotes_between(
            trade["symbol"], cursor[0], min(now, last_valid), now, since_received=trade["opened_at"],
            profile=trade.get("execution_profile"),
        ):
            if (ts, received) <= previous or (
                strict and deadline is not None and received > deadline
            ):
                continue
            gap = gap or ts - cursor[0] > MAX_QUOTE_AGE_MS
            cursor = ts, received
            side = bid if is_long else ask
            direction = 1 if is_long else -1
            stop_reference = side
            if passive:
                stop_reference = number(quote["bid_low" if is_long else "ask_high"])
            self._observe_excursion(trade, side)
            stop_hit = stop is not None and direction * (stop_reference - stop) <= 0
            target_hit = target is not None and (
                ts > trade["opened_at"] and level_hold.traded_through(quote, target, number(trade["price_step"]), -direction)
                if passive else direction * (side - target) >= 0)
            mark = quote.get("mark_price")
            liquidation_hit = liq is not None and mark is not None and direction * (mark - liq) <= 0
            close_reason = ("LIQUIDATION" if liquidation_hit else "TIME" if deadline is not None and ts >= deadline else
                            "SL" if stop_hit else "TP" if target_hit else None)
            amounts = self._exit_amounts(trade, quote, liquidation=liquidation_hit,
                                         passive_price=target if passive and close_reason == "TP" else None,
                                         stop_reference=stop_reference if passive and close_reason == "SL" else None)
            observe_exit_net(trade, as_json_number(amounts["pnl_net"]))
            if protection is not None and close_reason is None:
                state = trade["protection_state"]
                net_bps = float(amounts["pnl_net"]) / trade["notional"] * 10_000
                if ts < trade["opened_at"] + 2 * 60 * 60_000:
                    close_reason = observe_protection(protection, state, ts, float((bid + ask) / 2), net_bps)
                elif state.get("floor_bps") is not None and net_bps <= state["floor_bps"]:
                    close_reason = "BUFFERED_TRAIL"
            if trail is not None and not liquidation_hit:
                net = amounts["pnl_net"]
                peak = max(peak, net)
                trade["peak_net"] = as_json_number(peak)
                if close_reason is None:
                    estimated = max(number(trail), amounts["pnl_gross"] - net)
                    if net >= Decimal("1.5") * estimated:
                        close_reason = "COST_TARGET"
                    elif peak > 0 and net * 3 <= peak * 2:
                        close_reason = "PROFIT_PULLBACK"
            if close_reason is None and amounts["pnl_net"] > 0:
                if (trade.get("execution_profile") in TIMED_PROFILES
                        and ts >= trade["opened_at"]+level_hold.PROFIT_EXIT_DELAY_MS
                        and now - ts <= MAX_QUOTE_AGE_MS):
                    close_reason = "NET_PROFIT_30M"
                elif self.close_on_net_profit and not manual:
                    close_reason = "NET_PROFIT"
            if close_reason is not None:
                trade.update(last_quote_at=ts, last_quote_received_at=received, coverage_gap=gap)
                if manual and close_reason == "TIME":
                    break
                if close_reason in ("SL", "TP") and manual and self._source == "bybit":
                    trade["pending_market_exit"] = {"at": ts, "reason": close_reason}
                    if now >= deadline:
                        self._timed_order_exit(trade, now)
                        return
                    try:
                        self._close_paper_at_depth(trade, now, close_reason)
                    except ValueError:
                        self._db.execute("UPDATE trades SET details=? WHERE id=?",
                                         (encode(self._trade_details(trade)), trade["id"]))
                    return
                self._close_with_quote(trade, quote, ts, close_reason, amounts=amounts)
                return
        if liq is not None and now <= last_valid:
            latest = self.execution_snapshot(trade["symbol"], trade.get("execution_profile"))
            mark = latest.get("mark_price")
            if (mark is not None and self._fresh_snapshot(latest, now) and latest["ts"] <= last_valid
                    and (mark <= liq if is_long else mark >= liq)):
                self._close_with_quote(trade, latest, now, "LIQUIDATION", amounts=self._exit_amounts(trade, latest, liquidation=True))
                return
        if manual:
            trade["coverage_gap"] = gap
            if self._timed_order_exit(trade, now):
                return
        if strict and deadline is not None and now >= deadline:
            exit_quote = None
            for _, received, quote, *_ in self._quotes_between(
                trade["symbol"], max(trade["opened_at"], deadline - TIMED_EXIT_TOLERANCE_MS), deadline, now,
                since_received=trade["opened_at"], profile=trade.get("execution_profile"),
            ):
                if received <= deadline:
                    exit_quote = quote
            if exit_quote is None:
                self._close_without_quote(trade, deadline, "NO_QUOTE")
            else:
                trade["coverage_gap"] = gap
                self._close_with_quote(trade, exit_quote, deadline, "TIME")
            return
        if deadline is not None and now > last_valid + MAX_QUOTE_AGE_MS:
            self._close_without_quote(trade, last_valid, "NO_QUOTE")
            return
        gap = gap or now - cursor[0] > MAX_QUOTE_AGE_MS
        if cursor != previous or gap != trade.get("coverage_gap", False) or peak != initial_peak:
            trade.update(last_quote_at=cursor[0], last_quote_received_at=cursor[1], coverage_gap=gap)
            self._db.execute("UPDATE trades SET details=? WHERE id=?", (encode(self._trade_details(trade)), trade["id"]))

    @staticmethod
    def _trade_details(trade: dict) -> dict:
        return {key: value for key, value in trade.items() if key not in {
            "id", "signal_id", "session_id", "symbol", "action", "status", "opened_at", "deadline_at", "closed_at",
        }}

    def _update_trade(self, trade: dict, closed_at: int, fields: dict) -> None:
        body = self._trade_details(trade)
        body.update(fields)
        body["post_trade_review"] = review_trade(body)
        updated = self._db.execute("UPDATE trades SET status='CLOSED',closed_at=?,details=? WHERE id=? AND status='OPEN'",
                                   (closed_at, encode(body), trade["id"]))
        if updated.rowcount:
            self._last_depth_exit.pop(trade["id"], None)
            self.experience.settle(trade, closed_at, body)
            self._db.execute("INSERT OR IGNORE INTO closed_trade_events(trade_id) VALUES(?)", (trade["id"],))
        self._log("INFO", f"Виртуальная сделка завершена: {fields['close_reason']}", trade["session_id"])

    def experience_report(self) -> dict:
        with self._lock:
            return self.experience.report()

    def grade_summary(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT symbol, json_extract(details,'$.knowledge_context.scenario') AS scenario, "
                "json_extract(details,'$.entry_grade.accepted') AS accepted, "
                "COUNT(DISTINCT json_extract(details,'$.setup_key')) AS setups "
                "FROM signals WHERE json_type(details,'$.entry_grade')='object' "
                "GROUP BY symbol, scenario, accepted ORDER BY symbol, scenario, accepted",
            )
            return [dict(row) for row in rows]

    def _close_without_quote(self, trade: dict, now: int, reason: str) -> None:
        self._update_trade(trade, now, {
            "close_reason": reason, "exit_quote_at": None, "coverage_gap": True,
        })

    def _exit_amounts(self, trade: dict, quote: dict, *, liquidation: bool = False,
                      passive_price=None, stop_reference=None, market_reference=None) -> dict[str, Decimal]:
        bid, ask, midpoint = self._quote_values(quote)
        direction = 1 if trade["action"] == "LONG" else -1
        reference = bid if direction > 0 else ask
        entry = number(trade["entry_price"])
        size = number(trade["quantity"])
        slip = number(trade["slippage_rate"])
        if trade.get("execution_profile") == level_hold.PROFILE:
            depth = quote.get("bid_size" if direction > 0 else "ask_size")
            if depth is not None and number(depth) < size:
                slip += Decimal("0.0005")
        if stop_reference is not None:
            reference = stop_reference
        exit_price = (bankruptcy_price(entry, trade["leverage"], direction) if liquidation else
                      passive_price if passive_price is not None else
                      (reference if market_reference is None else market_reference) * (1 - direction * slip))
        fee = number(trade["target_fee_rate"] if passive_price is not None else trade["fee_rate"])
        fees = number(trade["fees"]) + size * exit_price * fee
        net = direction * (exit_price - entry) * size - fees
        gross = direction * ((exit_price if liquidation else midpoint) - number(trade["entry_mid"])) * size
        return {"exit_price": exit_price, "pnl_gross": gross, "pnl_net": net, "fees": fees,
                "slippage_cost": number(trade["slippage_cost"]) + (
                    0 if liquidation or passive_price is not None else size * abs(exit_price - reference)),
                "spread_cost": number(trade["spread_cost"]) + (
                    0 if liquidation or passive_price is not None else size * (ask - bid) / 2)}

    def _close_with_quote(self, trade: dict, quote: dict, closed_at: int, reason: str, *, amounts=None) -> None:
        amounts = self._exit_amounts(trade, quote) if amounts is None else amounts
        observed = {name: as_json_number(value) for name, value in amounts.items()}
        self._observe_excursion(trade, price(quote["bid" if trade["action"] == "LONG" else "ask"]))
        observe_exit_net(trade, observed["pnl_net"])
        self._update_trade(trade, closed_at, {
            "exit_quote_at": quote["ts"],
            "exit_received_at": quote.get("received_at", quote["ts"]), "close_reason": reason,
            **observed,
        })

    @staticmethod
    def _observe_excursion(trade, exit_quote):
        direction = 1 if trade["action"] == "LONG" else -1
        excursion = float(direction * (exit_quote / price(trade["entry_price"]) - 1) * 10_000)
        trade["mfe_bps"] = max(trade.get("mfe_bps", 0.0), excursion)
        trade["mae_bps"] = max(trade.get("mae_bps", 0.0), -excursion)

    def list_sessions(self, limit: int = 30) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._db.execute("SELECT * FROM sessions ORDER BY rowid DESC LIMIT ?", (limit,))]

    def _signal_record(self, row: sqlite3.Row) -> dict:
        result = record(row)
        result["user_confirmed"] = (result.get("confirmed_at") is not None or result["status"] == "CONFIRMED"
                                    or result.get("limit_state") in ("QUEUED", "RESTING"))
        if values := copy_values(result):
            result["copy_values"] = values
        if prediction := result.get("forecast"):
            settled = self._db.execute(
                "SELECT outcome,outcome_at,outcome_mid,brier FROM forecasts WHERE signal_id=?", (result["id"],)
            ).fetchone()
            if settled:
                prediction.update(dict(settled))
        if result["status"] == "ACTIVE" and result["expires_at"] <= self._clock():
            result["status"] = "EXPIRED"
        if result["status"] == "EXPIRED":
            if result.get("limit_state") == "RESTING":
                result["reason"] = "Лимит истёк без входа. Котировка и встречная сделка ни разу не прошли за лимит в одну секунду."
            elif result.get("limit_state") == "QUEUED":
                result["reason"] = "Срок заявки истёк до выставления лимита."
        return result

    def list_signals(self, session_id: str | None = None, symbol: str | None = None, limit: int = 100, *,
                     action: str | None = None, confirmed_only: bool = False) -> list[dict]:
        with self._lock:
            rows = self._recent_rows("signals", "created_at", session_id, symbol, limit,
                                     filters=(("action", action),), condition=SIGNAL_CONFIRMED if confirmed_only else None)
            return [self._signal_record(row) for row in rows]

    def signal(self, signal_id: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
            if not row:
                raise RecordNotFound("Сигнал не найден")
            return self._signal_record(row)

    def list_trades(self, session_id: str | None = None, limit: int = 100, *, symbol: str | None = None) -> list[dict]:
        with self._lock:
            return [record(row) for row in self._recent_rows("trades", "opened_at", session_id, symbol, limit)]

    def _recent_rows(self, table, time_column, session_id, symbol, limit, *, filters=(), condition=None):
        filters = [(field, value) for field, value in (("session_id", session_id), ("symbol", symbol), *filters)
                   if value is not None]
        clauses = [f"{field}=?" for field, _ in filters]
        if condition:
            clauses.append(condition)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self._db.execute(f"SELECT * FROM {table}{where} ORDER BY {time_column} DESC, rowid DESC LIMIT ?",
                                (*(value for _, value in filters), limit))

    def open_trades(self):
        with self._lock:
            return [record(row) for row in self._db.execute(
                "SELECT * FROM trades WHERE status='OPEN' ORDER BY opened_at DESC, rowid DESC",
            )]

    def closed_trade_events(self, after):
        with self._lock:
            return [(row["event_id"], record(row)) for row in self._db.execute(
                "SELECT e.id AS event_id,t.* FROM closed_trade_events e JOIN trades t ON t.id=e.trade_id "
                "WHERE e.id>? ORDER BY e.id LIMIT 40", (after,),
            )]

    def signal_alerts(self):
        with self._lock:
            return [self._signal_record(row) for row in self._db.execute(
                "SELECT s.* FROM signals s JOIN sessions a ON a.id=s.session_id "
                "WHERE s.status='ACTIVE' AND s.expires_at>? AND a.status='RUNNING' ORDER BY s.created_at", (self._clock(),),
            )]

    def logs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._db.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,))]

    def stats(self, session_id: str | None = None) -> dict:
        with self._lock:
            counts = self._db.execute(
                "SELECT COUNT(*) n, SUM(CASE WHEN action='WAIT' THEN 1 ELSE 0 END) waits FROM signals "
                "WHERE (? IS NULL OR session_id=?)", (session_id, session_id),
            ).fetchone()
            signals, waits = counts["n"], counts["waits"] or 0
            signal_rows = self._db.execute(
                "SELECT json_extract(details,'$.latency_ms') FROM signals WHERE (? IS NULL OR session_id=?) "
                "AND json_type(details,'$.latency_ms') IN ('integer','real')", (session_id, session_id),
            )
            latencies = sorted(row[0] for row in signal_rows)
            forecast_stats = self._db.execute(
                "SELECT COUNT(*) total,COUNT(brier) scored,AVG(brier) brier,"
                " SUM(outcome='NO_QUOTE') missing,SUM(outcome='TIE') ties"
                " FROM forecasts JOIN signals ON forecasts.signal_id=signals.id"
                " WHERE (? IS NULL OR signals.session_id=?)", (session_id, session_id),
            ).fetchone()
            comparison = self._db.execute(
                "SELECT COUNT(*) paired,"
                " AVG(outcome=CASE WHEN probability_up>probability_down THEN 'UP' ELSE 'DOWN' END) model_accuracy,"
                " AVG(outcome=json_extract(details,'$.forecast.python_direction')) python_accuracy"
                " FROM forecasts JOIN signals ON forecasts.signal_id=signals.id"
                " WHERE brier IS NOT NULL AND probability_up<>probability_down"
                " AND json_extract(details,'$.forecast.python_direction') IS NOT NULL"
                " AND (? IS NULL OR signals.session_id=?)", (session_id, session_id),
            ).fetchone()
            trade_rows = self._db.execute("SELECT * FROM trades WHERE (? IS NULL OR session_id=?) "
                                          "ORDER BY closed_at, rowid", (session_id, session_id))
            trades = [record(row) for row in trade_rows]
        closed = [trade for trade in trades if trade["status"] == "CLOSED"]
        settled = [trade for trade in closed if trade["pnl_net"] is not None]
        values = [number(trade["pnl_net"]) for trade in settled]
        gains = [value for value in values if value > 0]
        losses = [value for value in values if value < 0]
        margin = sum(number(trade["margin"]) for trade in settled)
        gross_pnl = sum((number(trade["pnl_gross"]) for trade in settled), Decimal(0))
        fees = sum((number(trade["fees"]) for trade in trades), Decimal(0))
        equity = peak = drawdown = Decimal(0)
        equity_curve = []
        for trade, value in zip(settled, values):
            equity += value
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            equity_curve.append({"time": trade["closed_at"], "value": as_json_number(equity)})
        return {
            "signals": signals, "waits": waits, "trades": len(trades), "open_trades": len(trades) - len(closed),
            "forecasts": forecast_stats["total"], "forecasts_scored": forecast_stats["scored"],
            "forecast_brier": forecast_stats["brier"], "forecast_brier_baseline": 0.25,
            "forecasts_missing": forecast_stats["missing"] or 0, "forecasts_tied": forecast_stats["ties"] or 0,
            "forecasts_compared": comparison["paired"], "forecast_model_accuracy": comparison["model_accuracy"],
            "forecast_python_accuracy": comparison["python_accuracy"],
            "closed_trades": len(closed), "settled_trades": len(settled), "wins": len(gains), "losses": len(losses),
            "gapped_trades": sum(bool(trade.get("coverage_gap")) for trade in closed),
            "net_pnl": as_json_number(equity), "gross_pnl": as_json_number(gross_pnl),
            "fees": as_json_number(fees), "win_rate": len(gains) / len(settled) if settled else None,
            "max_drawdown": as_json_number(drawdown), "profit_factor": as_json_number(sum(gains) / -sum(losses)) if losses else None,
            "expectancy": as_json_number(equity / len(settled)) if settled else None,
            "roi_on_margin": as_json_number(equity / margin) if margin else None,
            "signal_coverage": (signals - waits) / signals if signals else 0,
            "latency_p50_ms": latencies[ceil(len(latencies) * 0.50) - 1] if latencies else None,
            "latency_p95_ms": latencies[ceil(len(latencies) * 0.95) - 1] if latencies else None,
            "equity_curve": equity_curve,
        }
