"""Prespecified entries for a five-minute, chronological market study."""

from collections import defaultdict
from dataclasses import dataclass
from statistics import mean, median, pstdev

from replay_python_rules import STEP, STRATEGY, SYMBOLS

NAMES = {
    "breakout_volume": "Пробой часового диапазона с объёмом",
    "range_rejection": "Ложный пробой часового диапазона",
    "trend_retest": "Пробой по тренду с ретестом",
    "donchian": "Пробой двухчасового канала",
    "ema_cross": "Пересечение EMA 9 и 21",
    "ema_pullback": "Откат к EMA по тренду",
    "volume_impulse": "Продолжение импульса на высоком объёме",
    "momentum": "Часовой импульс по четырёхчасовому тренду",
    "bollinger_reentry": "Возврат внутрь полос Боллинджера",
    "rsi_reversal": "Выход RSI из зон 30 и 70",
    "vwap_reclaim": "Возврат за дневной VWAP",
    "compression": "Пробой после сжатия диапазона",
    "impulse_reversal": "Разворот после сильной свечи",
    "btc_eth": "Согласованное движение BTC и ETH",
}


@dataclass(frozen=True)
class Signal:
    at: int
    symbol: str
    side: int
    price: float
    atr: float
    level: float | None = None
    extreme: float | None = None
    retest: bool = False


def crossing(before, after, edge):
    return 1 if before <= edge < after else -1 if before >= edge > after else 0


def features(symbol, bars, entries):
    short = long = gain = loss = None
    previous = day = None
    vwap = turnover = volume = 0.0
    day_complete = False
    uninterrupted = 0
    alignment = {}
    for start, bar in sorted(bars.items()):
        at = start + STEP
        op, hi, lo, c, vol = (bar[key] for key in ("open", "high", "low", "close", "volume"))
        prior_day = start // 86_400_000
        if previous is None or start != previous["time"] + STEP:
            short = long = c
            gain = loss = 0.0
            uninterrupted = 0
            day_complete = False
        if prior_day != day:
            day, turnover, volume, vwap = prior_day, 0.0, 0.0, 0.0
            day_complete = start % 86_400_000 == 0
        old_cross, old_vwap = short - long, vwap
        old_rsi = 100 * gain / (gain + loss) if gain + loss else 50
        last_close = previous["close"] if previous else c
        change = c - last_close
        short += .2 * (c - short)
        long += (2 / 22) * (c - long)
        gain += (max(0, change) - gain) / 14
        loss += (max(0, -change) - loss) / 14
        rsi = 100 * gain / (gain + loss) if gain + loss else 50
        turnover += (hi + lo + c) / 3 * vol
        volume += vol
        vwap = turnover / volume if volume else c
        previous = bar
        uninterrupted += 1
        if uninterrupted < 50:
            continue
        history = [bars[t] for t in range(start - 49 * STEP, start, STEP)]
        closing = [row["close"] for row in history]
        ranges = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"]))
                  for a, b in zip(history[-15:-1], history[-14:])]
        atr = mean(ranges)
        if atr <= 0:
            continue
        vols = median(row["volume"] for row in history[-12:])
        candle_range = hi - lo
        body = c - op
        trend30 = (last_close - closing[-7]) / atr
        momentum60 = (c - closing[-12]) / atr
        old_momentum60 = (last_close - closing[-13]) / atr
        momentum240 = (c - closing[-48]) / atr

        def add(name, side, level=None, extreme=None, retest=False):
            if side:
                entries[name].append(Signal(at, symbol, side, c, atr, level, extreme, retest))

        setup, _ = STRATEGY.classify(history[-STRATEGY.rules.lookback_bars:] + [bar], at)
        if setup:
            add("breakout_volume" if setup.kind == "breakout" else "range_rejection", setup.direction,
                setup.boundary, setup.stop)
            if setup.kind == "breakout" and setup.direction * trend30 >= .75:
                add("trend_retest", setup.direction, setup.boundary, setup.stop, retest=True)
        upper, lower = max(row["high"] for row in history[-24:]), min(row["low"] for row in history[-24:])
        if trend30 > 0 and last_close <= upper < c - .05 * atr:
            add("donchian", 1, upper)
        if trend30 < 0 and last_close >= lower > c + .05 * atr:
            add("donchian", -1, lower)
        add("ema_cross", crossing(old_cross, short - long, 0))
        if short - long >= .5 * atr and lo <= short < c - .1 * atr and body > 0:
            add("ema_pullback", 1)
        if long - short >= .5 * atr and hi >= short > c + .1 * atr and body < 0:
            add("ema_pullback", -1)
        if vols > 0 and vol >= 1.5 * vols and abs(body) >= .8 * atr and abs(body) >= .6 * candle_range:
            add("volume_impulse", 1 if body > 0 else -1)
        if old_momentum60 <= 3 < momentum60 and momentum240 >= 3:
            add("momentum", 1)
        if old_momentum60 >= -3 > momentum60 and momentum240 <= -3:
            add("momentum", -1)
        average, sigma = mean(closing[-20:]), pstdev(closing[-20:])
        high_band, low_band = average + 2 * sigma, average - 2 * sigma
        if abs(short - long) < 1.25 * atr:
            if last_close <= low_band < c < average:
                add("bollinger_reentry", 1)
            if last_close >= high_band > c > average:
                add("bollinger_reentry", -1)
        if old_rsi <= 30 < rsi:
            add("rsi_reversal", 1)
        if old_rsi >= 70 > rsi:
            add("rsi_reversal", -1)
        if day_complete and start % 86_400_000 >= 12 * STEP and abs(c - vwap) >= .2 * atr:
            add("vwap_reclaim", crossing(last_close - old_vwap, c - vwap, 0))
        recent = history[-6:]
        if median(row["high"] - row["low"] for row in recent) <= .65 * atr and abs(body) >= .65 * atr:
            if c > max(row["high"] for row in recent):
                add("compression", 1)
            if c < min(row["low"] for row in recent):
                add("compression", -1)
        old_body = last_close - history[-1]["open"]
        if abs(old_body) >= 1.6 * atr and body * old_body < 0 and abs(body) >= max(.35 * atr, .5 * abs(old_body)):
            add("impulse_reversal", 1 if body > 0 else -1)
        alignment[at] = ((c - closing[-6]) / atr, body, c, atr)
    return alignment


def candidates(bars):
    entries = defaultdict(list)
    btc, eth = (features(symbol, bars[symbol], entries) for symbol in SYMBOLS)
    previous = None
    for at in sorted(eth.keys() & btc.keys()):
        b, (e, body, close, atr) = btc[at][0], eth[at]
        side = 1 if b >= 1.5 and e >= .4 and body > 0 else -1 if b <= -1.5 and e <= -.4 and body < 0 else 0
        if side and (previous is None or previous != (at - STEP, side)):
            entries["btc_eth"].append(Signal(at, "ETHUSDT", side, close, atr))
        previous = at, side
    return {name: sorted(entries[name], key=lambda s: (s.at, s.symbol)) for name in NAMES}
