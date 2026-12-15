"""Closed chart context and stop-aware calibration for the EMA pullback."""

from collections import defaultdict
from dataclasses import dataclass, replace
from statistics import mean

from .engine import EMA_CHART_PROFILE, Decision
from .intraday import (
    HORIZON, MINUTE_MS, PULLBACK_BRACKET_POLICY, STEP, Check, Entry, Pullback, build_exit_plan, exit_prices,
    funding_safe, invalidated, pullbacks, usable,
)
from .price_action import closed_window, direction, swings

MIN_SAMPLES = 12
MAX_SAMPLES = 100


@dataclass(frozen=True)
class PullbackPath:
    ends_at: int
    bars: tuple


def pullback_paths(bars, setups):
    """Store closed, non-overlapping paths in units of the signal's candle range."""
    by_time = {row[0]: row for row in bars}
    samples = {-1: [], 1: []}
    last_end = -1
    for setup in setups:
        if setup.at < last_end:
            continue
        rows = [by_time.get(at) for at in range(setup.at, setup.at + HORIZON, STEP)]
        if any(row is None for row in rows):
            continue
        opening = rows[0][1]
        relative = tuple(tuple((value / opening - 1) / setup.typical_range for value in row[1:5]) for row in rows)
        last_end = setup.at + HORIZON
        samples[setup.side].append(PullbackPath(last_end, relative))
    return samples


@dataclass(frozen=True)
class Bracket:
    side: int
    stop: float             # Executable bid for a long, ask for a short, before extra slippage.
    target: float           # Same price convention as the stop.
    quote_factor: float     # From chart mid to raw executable side.
    fill_factor: float      # From raw side to the simulated fill.

    def settle(self, bars):
        """Follow OHLC bars in order. When both levels touch, charge the stop."""
        if not bars:
            raise ValueError("Для расчёта сделки нужны свечи после входа")
        for index, (opening, high, low, close) in enumerate(bars):
            opening *= self.quote_factor
            adverse = (low if self.side > 0 else high) * self.quote_factor
            favorable = (high if self.side > 0 else low) * self.quote_factor
            if self.side * (opening - self.stop) <= 0:
                return "stop", opening * self.fill_factor, index
            if self.side * (opening - self.target) >= 0:
                return "target", self.target * self.fill_factor, index
            if self.side * (adverse - self.stop) <= 0:
                return "stop", self.stop * self.fill_factor, index
            if self.side * (favorable - self.target) >= 0:
                return "target", self.target * self.fill_factor, index
        return "time", close * self.quote_factor * self.fill_factor, index


def bracket_check(key, setup, books, funding, now, sizing):
    if setup is None or not 0 <= now - setup.at <= 45_000:
        return Check("no_setup"), None
    if not usable(books, (key,), now):
        return Check("stale_book", signal=True), None
    book = books[key]
    if setup.invalidation is None or invalidated(book, setup.side, setup.invalidation):
        return Check("setup_invalidated", signal=True), None
    if not funding_safe((key,), funding, now):
        return Check("funding_window", signal=True), None
    legs = sizing.position(books, ((key, setup.side, 1),))
    if legs is None:
        return Check("capital_or_order_limits", signal=True), None
    prices = exit_prices(legs, books, now)
    if prices is None:
        return Check("book_depth", signal=True), None
    leg, = legs
    side = leg.side
    raw_quote = book.bids[0][0] if side > 0 else book.asks[0][0]
    fill_factor = prices[0] / raw_quote
    planned_loss = -leg.pnl(setup.invalidation * fill_factor)
    if leg.liquidation is not None and side * (setup.invalidation - leg.liquidation) <= 0:
        return Check("stop_beyond_liquidation", signal=True), None
    plan = replace(build_exit_plan(legs, books, prices, policy=PULLBACK_BRACKET_POLICY,
                                   invalidation=setup.invalidation), structural_loss=planned_loss)
    target_fill = ((side + leg.fee) * leg.entry + plan.target / leg.quantity) / (side - leg.fee)
    if target_fill <= 0 or side * (target_fill - prices[0]) <= 0:
        return Check("invalid_target_price", signal=True), None
    bracket = Bracket(side, setup.invalidation, target_fill / fill_factor, raw_quote / book.midpoint, fill_factor)
    entry = Entry((key, setup.at), legs, HORIZON / MINUTE_MS, None, exit_plan=plan)
    return Check("feasible", entry, signal=True), bracket


def forecast_pullback(candidate, bracket, setup, samples):
    if candidate.entry is None:
        return candidate
    comparable = [sample for sample in samples if sample.ends_at <= setup.at][-MAX_SAMPLES:]
    if len(comparable) < MIN_SAMPLES:
        return Check("calibration_too_small", signal=True)
    entry = candidate.entry
    leg, = entry.legs
    mid, = entry.exit_plan.entry_mids
    outcomes = []
    for sample in comparable:
        prices = [tuple(mid * (1 + move * setup.typical_range) for move in bar) for bar in sample.bars]
        reason, exit_price, _ = bracket.settle(prices)
        outcomes.append((reason, leg.pnl(exit_price)))
    projected = mean(net for _, net in outcomes)
    details = {"calibration_samples": len(outcomes), "target_first": sum(reason == "target" for reason, _ in outcomes),
               "stop_first": sum(reason == "stop" for reason, _ in outcomes), "mean_net_usdt": projected,
               "calibration_horizon_minutes": HORIZON // MINUTE_MS}
    if projected <= 0:
        return Check("calibrated_net_nonpositive", projected=projected, signal=True)
    return Check("eligible", replace(entry, projected=projected, analysis=details), entry.eta, projected, True)


def aggregate_chart(rows, at):
    """Build closed M15/H1 candles from contiguous M5 rows."""
    charts = {}
    for minutes, length in ((15, 32), (60, 48)):
        step = minutes * MINUTE_MS
        end = at // step * step
        chart = []
        by_time = {row[0]: row for row in rows if end - length*step <= row[0] < end}
        for start in range(end - length*step, end, step):
            group = [by_time.get(t) for t in range(start, start+step, STEP)]
            if any(row is None for row in group):
                chart.clear()
                continue
            chart.append({"time": start, "high": max(row[2] for row in group), "low": min(row[3] for row in group)})
        charts[minutes] = chart
    return charts


def candle_confirmation(previous, latest, side):
    """A lower tail for buys; the exact mirror for sells."""
    opening, high, low, close = latest[1:5]
    extent = high - low
    if extent <= 0:
        return None
    close_location = (close-low if side > 0 else high-close) / extent
    tail = min(opening, close)-low if side > 0 else high-max(opening, close)
    if close_location >= .65 and tail >= .30 * extent:
        return "rejection_wick"
    prior_open, prior_close = previous[1], previous[4]
    if (side*(close-opening) >= .45*extent and side*(prior_close-prior_open) < 0
            and side*(opening-prior_close) <= 0 < side*(close-prior_open)):
        return "engulfing_body"
    return None


def chart_context(rows, setup):
    """Explain the closed candle at an already visible structural level."""
    recent = [row for row in rows if setup.at - 12*STEP <= row[0] < setup.at]
    if len(recent) < 3 or any(row[0] != setup.at - (len(recent)-i)*STEP for i, row in enumerate(recent)):
        return "chart_history", None
    # The zone must have been knowable before the trigger candle opened.
    charts = aggregate_chart(rows, setup.at - STEP)
    if len(charts[60]) < 20 or len(charts[15]) < 16:
        return "chart_history", None
    points = {minutes: swings(chart, str(minutes), radius=2) for minutes, chart in charts.items()}
    trend = direction(*points[60])
    side = setup.side
    if trend == -side:
        return "opposing_hour_structure", None
    previous, latest = recent[-2:]
    confirmation = candle_confirmation(previous, latest, side)
    if confirmation is None:
        return "missing_candle_confirmation", None
    tolerance = .35 * setup.typical_range * setup.close
    extreme = latest[3] if side > 0 else latest[2]
    touched = []
    obstacles = []
    for minutes, (highs, lows) in points.items():
        support, resistance = (lows, highs) if side > 0 else (highs, lows)
        for point in resistance:
            if side*(point.value-setup.close) > tolerance:
                obstacles.append(point.value)
            at_level = [row for row in recent[:-1] if row[0] >= point.confirmed_at]
            flipped = any(side*(a[4]-point.value) <= 0 and side*(b[4]-point.value) > tolerance
                          for a, b in zip(at_level, at_level[1:]))
            if flipped and not any(side*(row[4]-point.value) < -tolerance for row in at_level[-2:]):
                touched.append((point.value, minutes, point.at, "breakout_retest"))
        touched.extend((point.value, minutes, point.at, "tested_zone") for point in support)
    aligned = [item for item in touched if abs(extreme-item[0]) <= tolerance
               and side*(previous[4]-item[0]) >= 0 and side*(setup.close-item[0]) >= tolerance / 2]
    if not aligned:
        return "no_reaction_at_known_level", None
    level, timeframe, at, kind = min(aligned, key=lambda item: (abs(extreme-item[0]), -item[1], -item[2]))
    obstacle = min(obstacles, key=lambda value: side*(value-setup.close), default=None)
    return "ok", {"hour_structure": trend, "level": level, "level_timeframe_minutes": timeframe,
                   "level_at": at, "level_type": kind, "candle": confirmation,
                   "next_opposing_level": obstacle}


def visual_pullback(rows, at):
    """Find a visually confirmed reaction without requiring any EMA indicator."""
    window = rows[-14:]
    if len(window) != 14 or any(row[0] != at - (14-i)*STEP for i, row in enumerate(window)):
        return None, ("chart_history", None)
    previous, latest = window[-2:]
    _, _, high, low, close, *_ = latest
    typical_range = mean((row[2]-row[3])/row[4] for row in window[:-1])
    if typical_range <= 0:
        return None, ("chart_history", None)
    matches = []
    reason = "missing_candle_confirmation"
    for side in (1, -1):
        if candle_confirmation(previous, latest, side):
            setup = Pullback(at, side, close, typical_range, low if side > 0 else high)
            reason, evidence = chart_context(rows, setup)
            if evidence is not None:
                matches.append((setup, (reason, evidence)))
    if len(matches) == 1:
        return matches[0]
    return None, ("conflicting_chart_signals" if matches else reason, None)


def apply_chart(candidate, bracket, context):
    if candidate.entry is None:
        return candidate
    reason, evidence = context
    obstacle = evidence["next_opposing_level"] if evidence else None
    if obstacle is not None and bracket.side*(obstacle-bracket.target/bracket.quote_factor) <= 0:
        reason = "target_behind_opposing_level"
    if reason != "ok":
        return Check(reason, projected=candidate.projected, signal=True)
    entry = candidate.entry
    return replace(candidate, reason="eligible", entry=replace(entry, analysis={**(entry.analysis or {}), **evidence}))


class EmaChartStrategy:
    """Paper assistant profile using the selected EMA wick-and-level setup."""

    name = "Python · EMA, свечная тень и уровень"
    knowledge_version = "ema-chart-v1"
    execution_profile = EMA_CHART_PROFILE
    holding_seconds = 900
    timeframes = {"5": 750}

    def __init__(self):
        self._signals = {}

    def decide(self, snapshots):
        return {symbol: self._decision(symbol, snapshot) for symbol, snapshot in snapshots.items()}

    def _decision(self, symbol, snapshot):
        now = snapshot.get("snapshot_at_ms")
        if not snapshot.get("fresh") or type(now) is not int:
            return Decision("WAIT", "Ожидание свежей котировки EMA")
        boundary = now//STEP*STEP
        if now-boundary >= 45_000:
            return Decision("WAIT", "Ожидание следующей закрытой пятиминутки")
        previous = self._signals.get(symbol)
        if previous is not None and previous[0] == boundary:
            return previous[1]
        bars = snapshot.get("price_action_bars", {}).get("5", [])
        if not closed_window(bars, now, "5", self.timeframes["5"]):
            return Decision("WAIT", "Собирается непрерывная история пятиминутных свечей")
        rows = [(bar["time"], *(bar[k] for k in ("open", "high", "low", "close", "volume"))) for bar in bars]
        candidates = pullbacks(rows)
        if candidates and candidates[-1].at == boundary:
            setup = candidates[-1]
            _, context = chart_context(rows, setup)
        else:
            setup, context = None, None
        if context is not None and context["candle"] == "rejection_wick":
            level = context["level"]
            decision = Decision(
                "LONG" if setup.side > 0 else "SHORT",
                f"Откат к EMA и реакция длинной тенью у уровня {level:.8g}",
                stop_loss=setup.invalidation, invalidation_price=setup.invalidation,
                setup_key=f"{self.knowledge_version}:{setup.at}:{setup.side}",
                invalidation="Котировка достигла стопа или истёк срок входа",
                evidence=(f"Уровень подтверждён на {context['level_timeframe_minutes']} мин",
                          f"Стоп по границе сигнальной свечи {setup.invalidation:.8g}"),
                knowledge_version=self.knowledge_version,
                knowledge_context={**context, "scenario": self.execution_profile, "boundary": level,
                                   "typical_range": setup.typical_range*setup.close, "signal_at_ms": setup.at},
            )
        else:
            decision = Decision("WAIT", "Откат EMA с реакцией длинной тенью у уровня не подтверждён",
                                knowledge_version=self.knowledge_version)
        self._signals[symbol] = boundary, decision
        return decision
