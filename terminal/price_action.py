"""Causal price-action rules for closed M1/M5/M15 bars and executable quotes."""

from dataclasses import dataclass
from datetime import datetime
from statistics import median
from zoneinfo import ZoneInfo

from .engine import Decision, RiskSettings

MINUTE = 60_000
VERSION = "price-action-v1"
TIMEFRAMES = {"1": 64, "5": 36, "15": 36}
NAMES = {
    "S01": "Продолжение после структурного пробоя",
    "S02": "Пробой наклонной линии и ретест",
    "S03": "Продолжение через FVG",
    "S04": "Смена структуры и возврат в FVG",
    "S05": "Прокол уровня и возврат",
    "S06": "Подтверждённый выход из диапазона",
    "S07": "Разворот после ложного пробоя",
}
PRIORITY = ("S02", "S04", "S01", "S03", "S06", "S05", "S07")
NY = ZoneInfo("America/New_York")


def risk_settings():
    return RiskSettings(quote_notional="500", max_trade_loss="1", max_session_loss="2", max_daily_loss="3",
                        max_equity_drawdown="8", cooldown_seconds=60)


@dataclass(frozen=True)
class Rules:
    pivot_radius: int = 3
    atr_bars: int = 14
    volume_bars: int = 20
    tolerance_atr: float = .15
    min_relative_volume: float = .8
    wait_bars: int = 7
    ny_only: bool = False


@dataclass(frozen=True)
class Swing:
    at: int
    confirmed_at: int
    value: float


@dataclass(frozen=True)
class Setup:
    strategy: str
    side: int
    event_at: int
    confirmed_at: int
    boundary: float
    stop: float
    atr: float
    relative_volume: float
    regime: str
    context_15m: int
    context_5m: int
    high_volatility: bool
    reference: float
    anchors: tuple[Swing, ...] = ()
    zone: tuple[float, float] | None = None
    formed_at: int | None = None

    @property
    def key(self):
        return f"{VERSION}:{self.strategy}:{self.event_at}:{self.side}"


def closed_window(bars, at, interval, length):
    step = int(interval) * MINUTE
    end = at // step * step
    return len(bars) == length and all(
        bar.get("confirmed") is True and bar["time"] == start
        for bar, start in zip(bars, range(end - length * step, end, step), strict=True)
    )


def swings(bars, interval, radius=3):
    highs, lows = [], []
    for i in range(radius, len(bars) - radius):
        bar = bars[i]
        neighbours = bars[i-radius:i] + bars[i+1:i+radius+1]
        confirmed_at = bars[i + radius]["time"] + int(interval) * MINUTE
        if all(bar["high"] > other["high"] for other in neighbours):
            highs.append(Swing(bar["time"], confirmed_at, bar["high"]))
        if all(bar["low"] < other["low"] for other in neighbours):
            lows.append(Swing(bar["time"], confirmed_at, bar["low"]))
    return highs, lows


def confirmed_points(points, at):
    return [point for point in points if point.confirmed_at <= at][-2:]


def direction(highs, lows):
    if min(len(highs), len(lows)) < 2:
        return 0
    if highs[-1].value > highs[-2].value and lows[-1].value > lows[-2].value:
        return 1
    if highs[-1].value < highs[-2].value and lows[-1].value < lows[-2].value:
        return -1
    return 0


def true_ranges(bars):
    return [max(bar["high"] - bar["low"], abs(bar["high"] - prev["close"]), abs(bar["low"] - prev["close"]))
            for prev, bar in zip(bars, bars[1:])]


def fvg(first, third):
    if third["low"] > first["high"]:
        return 1, first["high"], third["low"]
    if third["high"] < first["low"]:
        return -1, third["high"], first["low"]
    return None


def line_price(anchors, when):
    first, second = anchors
    return first.value + (second.value - first.value) * (when - first.at) / (second.at - first.at)


def range_levels(bars, atr):
    upper = max(bar["high"] for bar in bars)
    lower = min(bar["low"] for bar in bars)
    tolerance = .3 * atr
    if (upper - lower <= 6 * atr and sum(upper - bar["high"] <= tolerance for bar in bars) >= 2
            and sum(bar["low"] - lower <= tolerance for bar in bars) >= 2):
        return lower, upper
    return None


def ny_session(at):
    clock = datetime.fromtimestamp(at / 1000, NY)
    return clock.weekday() < 5 and 570 <= clock.hour * 60 + clock.minute < 690


def retest(bars, index, side, anchors, level, tolerance):
    """A retest and its confirmation must occur on separate closed bars."""
    touched = None
    for bar in bars[index+1:]:
        current = line_price(anchors, bar["time"]) if anchors else level
        if side * (bar["close"] - current) < -tolerance:
            return None
        if touched is not None and side * (bar["close"] - current) > tolerance:
            return (bar, touched, current) if bar is bars[-1] else None
        if bar["low"] <= current + tolerance and bar["high"] >= current - tolerance:
            touched = bar
    return None


class PriceActionStrategy:
    name = "Python · структура рынка"
    knowledge_version = VERSION
    timeframes = TIMEFRAMES
    holding_seconds = 300

    def __init__(self, rules=None, *, enabled=PRIORITY):
        self.rules = rules or Rules()
        self.enabled = tuple(enabled)
        if not self.enabled or set(self.enabled) - NAMES.keys():
            raise ValueError("Неизвестная стратегия Price Action")
        self._windows = {}
        self._higher = {}

    def scan(self, symbol, windows, at):
        if any(not closed_window(windows.get(interval, []), at, interval, length)
               for interval, length in TIMEFRAMES.items()):
            return (), "Нужна непрерывная история закрытых свечей M1, M5 и M15"
        if self.rules.ny_only and not ny_session(at):
            return (), "Вне экспериментального окна Нью-Йорка 09:30–11:30"
        bars = windows["1"]
        key = tuple(tuple(windows[interval][-1].values()) for interval in TIMEFRAMES)
        cached = self._windows.get(symbol)
        if cached and cached[0] == key:
            return cached[1:]
        higher = []
        for interval in ("15", "5"):
            series = windows[interval]
            higher_key = symbol, interval
            previous = self._higher.get(higher_key)
            bar_key = (series[0]["time"], tuple(series[-1].values()))
            if not previous or previous[0] != bar_key:
                extremes = swings(series, interval, self.rules.pivot_radius)
                previous = bar_key, direction(*(confirmed_points(group, at) for group in extremes))
                self._higher[higher_key] = previous
            higher.append(previous[1])
        result = self._scan(bars, *higher)
        message = "Закрытые свечи пока не подтвердили торговый сценарий"
        self._windows[symbol] = key, result, message
        return result, message

    def _scan(self, bars, context_15m, context_5m):
        cfg = self.rules
        highs, lows = swings(bars, "1", cfg.pivot_radius)
        ranges = true_ranges(bars)
        latest = bars[-1]
        setups = []
        # Include earlier CHoCH bars because FVG may appear on a later close.
        reversals = {}
        for i in range(len(bars) - cfg.wait_bars - 4, len(bars)):
            bar, prev = bars[i], bars[i-1]
            recent = ranges[i-cfg.atr_bars-1:i-1]
            atr = sum(recent) / cfg.atr_bars
            avg_volume = sum(item["volume"] for item in bars[i-cfg.volume_bars:i]) / cfg.volume_bars
            if min(atr, avg_volume) <= 0:
                continue
            volume = bar["volume"] / avg_volume
            tol = cfg.tolerance_atr * atr
            known_highs, known_lows = (confirmed_points(group, bar["time"]) for group in (highs, lows))
            local = direction(known_highs, known_lows)
            bounded = range_levels(bars[i-18:i], atr)
            regime = "up" if context_15m > 0 else "down" if context_15m < 0 else "range" if bounded else "neutral"
            high_vol = atr > 1.6 * median(ranges[max(0, i-36):i-1])
            expires = len(bars) - 1 - i > cfg.wait_bars
            zone = fvg(bars[i-2], bar)
            for side, points in ((1, known_highs), (-1, known_lows)):
                if not points:
                    continue
                level = points[-1].value
                extreme = "low" if side > 0 else "high"
                continuation = context_15m == side and context_5m != -side
                clear_context = context_15m != -side

                def add(strategy, event, boundary, stop, reference, *, anchors=(), gap=None, formed=None):
                    if not expires and strategy in self.enabled:
                        setups.append(Setup(strategy, side, event, formed or latest["time"] + MINUTE, boundary, stop, atr,
                                            volume, regime, context_15m, context_5m, high_vol, reference,
                                            tuple(anchors), gap, formed))

                broken = side * (prev["close"] - level) <= 0 and side * (bar["close"] - level) > tol
                if broken and volume >= cfg.min_relative_volume:
                    if local == -side:
                        reversals[side] = (i, None)
                    if not expires and local == side and continuation:
                        found = retest(bars, i, side, (), level, tol)
                        if found:
                            confirmed, touched, _ = found
                            add("S01", bar["time"], level, touched[extreme] - side * tol, confirmed["close"])
                if (not expires and clear_context and volume >= cfg.min_relative_volume and len(points) == 2
                        and side * (points[-1].value - points[0].value) < 0
                        and side * (prev["close"] - line_price(points, prev["time"])) <= 0
                        and side * (bar["close"] - line_price(points, bar["time"])) > tol):
                    found = retest(bars, i, side, points, level, tol)
                    if found:
                        confirmed, touched, boundary = found
                        add("S02", bar["time"], boundary, touched[extreme] - side * tol, confirmed["close"], anchors=points)
                if zone and zone[0] == side and zone[2] - zone[1] >= tol:
                    reversal = reversals.get(side)
                    if reversal and i - reversal[0] <= 3 and reversal[1] is None:
                        reversal = (reversal[0], i)
                        reversals[side] = reversal
                    boundary = zone[1] if side > 0 else zone[2]
                    is_intact = not any(side * (later[extreme] - boundary) <= 0 for later in bars[i+1:])
                    if is_intact:
                        center = (zone[1] + zone[2]) / 2
                        impulse_stop = (min(boundary, bars[i-1][extreme]) if side > 0
                                        else max(boundary, bars[i-1][extreme])) - side * tol
                        if continuation and local == side:
                            add("S03", bar["time"], boundary, impulse_stop, center, gap=zone[1:], formed=bar["time"]+MINUTE)
                        if clear_context and reversal and reversal[1] == i:
                            add("S04", bars[reversal[0]]["time"], boundary, impulse_stop, center,
                                gap=zone[1:], formed=bar["time"]+MINUTE)
                # Each reversal needs a separate closed confirmation after the failed move.
                if i == len(bars)-2 and clear_context:
                    supports = known_lows if side > 0 else known_highs
                    if supports:
                        support = supports[-1].value
                        confirmed = side * (latest["close"] - bar["open"]) > tol
                        returned = side * (bar["close"] - support) > tol
                        if confirmed and returned and side * (bar[extreme] - support) < -tol:
                            add("S05", bar["time"], support, bar[extreme] - side * tol, latest["close"])
                        if (confirmed and returned and supports[-1].confirmed_at <= prev["time"]
                                and side * (prev["close"] - support) < -tol):
                            add("S07", prev["time"], support, bar[extreme] - side * tol, latest["close"])
                if i == len(bars)-2 and bounded and clear_context and volume >= cfg.min_relative_volume:
                    edge = bounded[1] if side > 0 else bounded[0]
                    if (side * (prev["close"] - edge) <= 0 and side * (bar["close"] - edge) > tol
                            and side * (latest["close"] - edge) > tol):
                        protected = min(bar[extreme], latest[extreme]) if side > 0 else max(bar[extreme], latest[extreme])
                        add("S06", bar["time"], edge, protected - side * tol, latest["close"])
        return tuple(setups)

    def consider(self, setup, snapshot):
        bid, ask = snapshot.get("bid"), snapshot.get("ask")
        at = snapshot.get("snapshot_at_ms")
        if (not snapshot.get("fresh") or type(at) is not int or at < setup.confirmed_at
                or bid is None or ask is None or not 0 < bid < ask):
            return None
        protective, entry = (bid, ask) if setup.side > 0 else (ask, bid)
        if setup.side * (protective - setup.boundary) <= 0 or setup.side * (protective - setup.stop) <= 0:
            return None
        if setup.zone:
            # The executable bid or ask itself must reach the middle neighbourhood of the gap.
            tolerance = min((setup.zone[1] - setup.zone[0]) * .25, setup.atr * self.rules.tolerance_atr)
            if abs(entry - setup.reference) > tolerance:
                return None
        else:
            tolerance = .65 * setup.atr
            if abs(entry - setup.reference) > tolerance:
                return None
        scenario = NAMES[setup.strategy]
        context = {"scenario": setup.strategy, "scenario_title": scenario, "boundary": setup.boundary,
                   "typical_range": setup.atr, "rvol": setup.relative_volume, "regime": setup.regime,
                   "context_15m": setup.context_15m, "context_5m": setup.context_5m,
                   "event_at": setup.event_at, "confirmed_at": setup.confirmed_at, "zone": setup.zone,
                   "entry_reference": setup.reference, "entry_tolerance": tolerance,
                   "zone_formed_at": setup.formed_at, "midpoint": setup.reference if setup.zone else None,
                   "zone_status": "TOUCHED" if setup.zone else None, "touched_at": at if setup.zone else None,
                   "anchors": [{"at": x.at, "confirmed_at": x.confirmed_at, "price": x.value} for x in setup.anchors],
                   "factors": {"high_volatility": setup.high_volatility}}
        return Decision("LONG" if setup.side > 0 else "SHORT", f"{setup.strategy} · {scenario}. Уровень {setup.boundary:.8g}.",
                        stop_loss=setup.stop, setup_key=setup.key, invalidation_price=setup.boundary,
                        invalidation="Возврат за защищённый уровень или истечение времени входа",
                        evidence=(f"ATR M1 {setup.atr:.8g}", f"Объём {setup.relative_volume:.2f}× среднего",
                                  f"Режим {setup.regime}, контекст M15 {setup.context_15m:+d}, M5 {setup.context_5m:+d}"),
                        knowledge_version=VERSION, knowledge_context=context)

    def decide(self, snapshots):
        result = {}
        for symbol, snapshot in snapshots.items():
            at = snapshot.get("snapshot_at_ms")
            if not snapshot.get("fresh") or type(at) is not int:
                result[symbol] = Decision("WAIT", "Нет свежей исполнимой котировки", knowledge_version=VERSION)
                continue
            setups, reason = self.scan(symbol, snapshot.get("price_action_bars", {}), at)
            available = [(setup, decision) for setup in setups if (decision := self.consider(setup, snapshot))]
            if len({setup.side for setup, _ in available}) > 1:
                reason = "Подтверждённые сценарии указывают в разные стороны"
            elif available:
                result[symbol] = min(available, key=lambda item: (self.enabled.index(item[0].strategy), -item[0].event_at))[1]
                continue
            elif setups:
                reason = "Сценарий найден, ждём исполнимую цену у уровня подтверждения"
            waiting = {"waiting_setups": [{"setup_key": item.key, "strategy": item.strategy, "side": item.side,
                                           "event_at": item.event_at, "confirmed_at": item.confirmed_at,
                                           "zone": list(item.zone) if item.zone else None, "zone_formed_at": item.formed_at,
                                           "zone_status": "WAITING_FOR_MIDPOINT" if item.zone else None}
                                          for item in setups[:6]]} if setups else None
            result[symbol] = Decision("WAIT", reason, knowledge_version=VERSION, knowledge_context=waiting)
        return result
