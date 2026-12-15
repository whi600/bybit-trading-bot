"""Rule-based candidates using five-minute candles and executable quotes."""

from dataclasses import dataclass
import json
from math import isfinite
from pathlib import Path
from statistics import median

from .engine import Decision
from .experience import ScenarioBook

RULES_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "python-rules.json"


@dataclass(frozen=True)
class RuleSettings:
    version: str
    interval_minutes: int
    lookback_bars: int
    minimum_breach_bps: float
    minimum_relative_volume_breakout: float
    minimum_relative_volume_failure: float
    minimum_body_fraction: float
    minimum_wick_fraction: float
    max_breakout_chase_ranges: float
    max_confirmation_drift_ranges: float
    stop_buffer_ranges: float

    def __post_init__(self):
        if (not isinstance(self.version, str) or not self.version.strip()
                or type(self.interval_minutes) is not int or self.interval_minutes != 5
                or type(self.lookback_bars) is not int):
            raise ValueError("Неподдерживаемая версия или интервал правил")
        if not 3 <= self.lookback_bars <= 100:
            raise ValueError("Недопустимая длина диапазона")
        for field in self.__dataclass_fields__:
            if field in ("version", "interval_minutes", "lookback_bars"):
                continue
            value = getattr(self, field)
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise ValueError(f"Недопустимый порог правила: {field}")
        if max(self.minimum_body_fraction, self.minimum_wick_fraction) > 1:
            raise ValueError("Доля тела или тени свечи должна быть не больше единицы")

    @classmethod
    def load(cls, path=RULES_PATH):
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))

    @property
    def window_size(self):
        return self.lookback_bars + 1


@dataclass(frozen=True)
class Setup:
    kind: str
    direction: int
    candle_at: int
    close: float
    boundary: float
    stop: float
    typical_range: float
    relative_volume: float
    prior_move_ranges: float = 0

    @property
    def key(self):
        return f"{self.candle_at}:{self.kind}:{self.direction}"


class PythonStrategy:
    name = "Python · правила рынка"

    def __init__(self, rules=None, *, book=None):
        self.rules = rules or RuleSettings.load()
        self.book = book or ScenarioBook()
        self.knowledge_version = f"{self.rules.version}/{self.book.version}"
        self.window_size = self.rules.window_size
        self._windows = {}
        self.experience = None

    def classify(self, bars, at):
        """Return a completed setup and a diagnostic. No quote or future bar enters this step."""
        rules = self.rules
        step = rules.interval_minutes * 60_000
        boundary_at = at // step * step
        if len(bars) != self.window_size:
            return None, "Ожидание непрерывной истории закрытых свечей 5м"
        for bar, start in zip(bars, range(boundary_at - len(bars) * step, boundary_at, step)):
            if bar["time"] != start or bar.get("confirmed") is not True:
                return None, "Ожидание непрерывной истории закрытых свечей 5м"
        *prior, last = bars
        upper = max(bar["high"] for bar in prior)
        lower = min(bar["low"] for bar in prior)
        typical_range = median(
            max(bar["high"] - bar["low"], abs(bar["high"] - prev["close"]), abs(bar["low"] - prev["close"]))
            for prev, bar in zip(prior, prior[1:])
        )
        typical_volume = median(bar["volume"] for bar in prior)
        size = last["high"] - last["low"]
        if min(typical_range, typical_volume, size) <= 0:
            return None, "Свечи не дают диапазона или опорного объёма"
        volume = last["volume"] / typical_volume
        prior_move = (prior[-1]["close"] - prior[0]["close"]) / typical_range
        opening, close = last["open"], last["close"]
        buffer = typical_range * rules.stop_buffer_ranges
        candidates = []
        for side, level, extreme in ((1, upper, last["high"]), (-1, lower, last["low"])):
            crossing = level * rules.minimum_breach_bps / 10_000
            if side * (extreme - level) < crossing:
                continue
            if (side * (close - level) >= crossing and side * (opening - level) <= 0
                    and side * (close - opening) / size >= rules.minimum_body_fraction
                    and volume >= rules.minimum_relative_volume_breakout):
                candidates.append(Setup("breakout", side, last["time"], close, level,
                                        level - side * buffer, typical_range, volume, prior_move))
            elif (lower < close < upper and side * (level - close) >= crossing
                    and side * (extreme - (max(opening, close) if side > 0 else min(opening, close)))
                    / size >= rules.minimum_wick_fraction
                    and volume >= rules.minimum_relative_volume_failure):
                candidates.append(Setup("failed_breakout", -side, last["time"], close, level,
                                        extreme + side * buffer, typical_range, volume, prior_move))
        candidates = [setup for setup in candidates if setup.kind in self.book.cards]
        if len(candidates) == 1:
            return candidates[0], ""
        if candidates:
            return None, "Закрытая свеча дала противоречивые признаки на обеих границах"
        return None, "Пробой или возврат за уровень пока не подтверждён свечой и объёмом"

    def confirm(self, setup, snapshot):
        rules = self.rules
        side = setup.direction
        bid, ask = snapshot.get("bid"), snapshot.get("ask")
        if not snapshot.get("fresh") or bid is None or ask is None or not 0 < bid < ask:
            return self.wait("Нет свежей цены покупки и продажи")
        protected_quote = bid if side > 0 else ask
        mid = (bid + ask) / 2
        if side * (protected_quote - setup.boundary) <= 0:
            return self.wait("Котировка ещё не удерживает нужную сторону уровня")
        if abs(mid - setup.close) > rules.max_confirmation_drift_ranges * setup.typical_range:
            return self.wait("Котировка ушла слишком далеко от закрытия сигнальной свечи")
        if (setup.kind == "breakout"
                and side * (mid - setup.boundary) > rules.max_breakout_chase_ranges * setup.typical_range):
            return self.wait("Цена уже слишком далеко за уровнем для входа по пробою")
        if setup.kind not in self.book.cards:
            return self.wait("Сценарий отсутствует в базе знаний")
        action = "LONG" if side > 0 else "SHORT"
        context = self.book.context(setup, snapshot)
        if self.experience is not None:
            context["verified_factors"] = self.experience.verified(snapshot.get("source"), context, action)
        title = context["scenario_title"]
        return Decision(
            action,
            f"{title} на 5м. Объём {setup.relative_volume:.2f}× медианы, уровень {setup.boundary:.8g}.",
            stop_loss=setup.stop,
            invalidation_price=setup.boundary,
            setup_key=setup.key,
            invalidation="Котировка вернулась за уровень подтверждения или истекло окно входа",
            evidence=(f"Закрытие сигнальной свечи {setup.close:.8g}",
                      f"Медианный истинный диапазон {setup.typical_range:.8g}",
                      f"Объём свечи {setup.relative_volume:.2f}× медианы предыдущих свечей",
                      f"Граница сценария {setup.boundary:.8g} удерживается по исполнимой котировке"),
            knowledge_version=self.knowledge_version,
            knowledge_context=context,
        )

    def wait(self, reason):
        return Decision("WAIT", reason, knowledge_version=self.knowledge_version)

    def decide(self, snapshots):
        decisions = {}
        for symbol, snapshot in snapshots.items():
            at = snapshot.get("snapshot_at_ms")
            if not snapshot.get("fresh") or type(at) is not int:
                decisions[symbol] = self.wait("Нет свежей цены покупки и продажи")
                continue
            bars = snapshot.get("strategy_bars", ())
            key = (at // 300_000, tuple(tuple(bar.values()) for bar in bars))
            cached = self._windows.get(symbol)
            if not cached or cached[0] != key:
                setup, reason = self.classify(bars, at)
                self._windows[symbol] = (key, setup, reason)
            else:
                _, setup, reason = cached
            decisions[symbol] = self.confirm(setup, snapshot) if setup else self.wait(reason)
        return decisions
