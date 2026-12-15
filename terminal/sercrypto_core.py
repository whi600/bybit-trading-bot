"""Original SerCrypto v1 signal and paper sizing from the standalone lab."""

from dataclasses import dataclass
import json
from math import floor, isfinite
from pathlib import Path
from statistics import StatisticsError, correlation, mean, median

ROOT = Path(__file__).resolve().parent.parent
M5 = 300_000
M15 = 3 * M5
DAY = 86_400_000
ENTRY_WINDOW_MS = 90_000

@dataclass(frozen=True)
class Instrument:
    symbol: str
    listed: int
    tick: float
    step: float
    minimum_qty: float
    minimum_value: float
    maximum_market_qty: float
    maximum_leverage: float
    funding_interval_ms: int


@dataclass(frozen=True)
class Bar:
    at: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    turnover: float


def crypto_perpetual(item):
    return (item.get("quoteCoin") == "USDT" and item.get("contractType") == "LinearPerpetual"
            and item.get("symbolType") in ("", "innovation", None) and not item.get("underlyingTicker")
            and not item.get("isPreListing"))


def roll15(bars):
    grouped = {}
    for bar in bars:
        grouped.setdefault(bar.at // M15 * M15, []).append(bar)
    return [Bar(at, group[0].open, max(bar.high for bar in group), min(bar.low for bar in group),
                group[-1].close, sum(bar.volume for bar in group), sum(bar.turnover for bar in group))
            for at, group in grouped.items()
            if [bar.at for bar in group] == [at, at + M5, at + 2 * M5]]


@dataclass(frozen=True)
class Rules:
    version: str
    min_turnover_usdt: float
    min_daily_change: float
    max_daily_change: float
    limit_candidates: int
    correlation_bars: int
    max_btc_correlation: float
    volume_spike: float
    minimum_impulse: float
    pivot_window: int
    pivot_min_separation: int
    line_tolerance: float
    breakout_buffer: float
    target_buffer: float
    initial_usdt: float
    leverage: int
    risk_fraction: float
    minimum_net_rr: float
    max_minutes: int
    fee_rate: float
    slippage_bps: float
    max_spread_bps: float
    max_entry_drift_bps: float

    @classmethod
    def load(cls, path: Path = ROOT / "knowledge" / "sercrypto-v1.json"):
        document = json.loads(path.read_text(encoding="utf-8"))
        document.pop("sources")
        return cls(**document)


@dataclass(frozen=True)
class Context:
    change: float
    turnover: float


@dataclass(frozen=True)
class Setup:
    symbol: str
    at: int
    first_at: int
    first_high: float
    second_at: int
    second_high: float
    line: float
    stop: float
    target: float
    signal_close: float
    volume_spike: float
    btc_correlation: float
    impulse: float
    daily_change: float
    daily_turnover: float

    @property
    def key(self):
        return f"{self.symbol}:{self.first_at}:{self.second_at}"


def eligible_contracts(rows, context, rules, at):
    picked = []
    # Contracts listed less than three days ago lack a stable comparison window.
    for symbol, metrics in rows.items():
        if symbol == "BTCUSDT" or symbol not in context or at - context[symbol].listed < 3 * DAY:
            continue
        if (rules.min_daily_change <= metrics.change <= rules.max_daily_change
                and metrics.turnover >= rules.min_turnover_usdt):
            picked.append(symbol)
    return picked


def screen(rows, context, rules, at):
    picked = eligible_contracts(rows, context, rules, at)
    return sorted(picked, key=lambda symbol: (-rows[symbol].change, -rows[symbol].turnover, symbol))[:rules.limit_candidates]


def relative_strength(alt, btc, end):
    """Remove estimated BTC exposure from the four latest closed M15 returns."""
    end = end // M15 * M15
    wanted = list(range(end - 49 * M15, end, M15))
    alt_prices = {bar.at: bar.close for bar in alt}
    btc_prices = {bar.at: bar.close for bar in btc}
    if any(alt_prices.get(at, 0) <= 0 or btc_prices.get(at, 0) <= 0 for at in wanted):
        return None
    returns = [(alt_prices[b] / alt_prices[a] - 1, btc_prices[b] / btc_prices[a] - 1)
               for a, b in zip(wanted, wanted[1:])]
    training = returns[:-4]
    avg_alt, avg_btc = (mean(values) for values in zip(*training))
    variance = sum((b - avg_btc)**2 for _, b in training)
    if variance == 0:
        return None
    beta = sum((a - avg_alt) * (b - avg_btc) for a, b in training) / variance
    value = sum(a - beta * b for a, b in returns[-4:])
    return value if isfinite(value) else None


def rank_relative(names, contexts, histories, at, limit):
    btc = histories["BTCUSDT"][0]
    scored = {}
    for symbol in names:
        if symbol in histories:
            score = relative_strength(histories[symbol][0], btc, at)
            if score is not None:
                scored[symbol] = score
    ranked = sorted(scored, key=lambda s: (-scored[s], -contexts[s].turnover, s))[:limit]
    return ranked, scored


def btc_correlation(alt, btc, span, end):
    wanted = list(range(end - (span + 1) * M15, end, M15))
    alt_close = {bar.at: bar.close for bar in alt if wanted[0] <= bar.at < end}
    btc_close = {bar.at: bar.close for bar in btc if wanted[0] <= bar.at < end}
    if any(at not in alt_close or at not in btc_close for at in wanted):
        return None
    alt_returns = [alt_close[b] / alt_close[a] - 1 for a, b in zip(wanted, wanted[1:])]
    btc_returns = [btc_close[b] / btc_close[a] - 1 for a, b in zip(wanted, wanted[1:])]
    try:
        return correlation(alt_returns, btc_returns)
    except StatisticsError:
        return None


def detect(symbol, bars15, bars5, btc15, context, rules, at):
    cutoff = at // M15 * M15
    bars15 = [bar for bar in bars15 if bar.at + M15 <= cutoff][-64:]
    bars5 = [bar for bar in bars5 if bar.at + M5 <= at][-64:]
    history = max(rules.pivot_window + 24, rules.correlation_bars + 1)
    if (len(bars15) < history or len(bars5) < 2 or bars5[-1].at + M5 != at
            or bars5[-2].at + M5 != bars5[-1].at
            or any(a.at + M15 != b.at for a, b in zip(bars15[-44:], bars15[-43:]))):
        return None, "history_gap"
    latest, prior = bars5[-1], bars5[-2]
    if latest.close <= latest.open:
        return None, "no_bullish_confirmation"
    peaks = [i for i in range(len(bars15) - rules.pivot_window, len(bars15) - 1)
             if bars15[i].high > bars15[i - 1].high and bars15[i].high > bars15[i + 1].high]
    found = "no_descending_line"
    for second in reversed(peaks):
        if len(bars15) - second > 12:
            break
        b = bars15[second]
        for first in reversed(peaks):
            if second - first < rules.pivot_min_separation:
                continue
            a = bars15[first]
            if a.high <= b.high:
                continue
            slope = (b.high - a.high) / (b.at - a.at)

            def line(ts):
                return a.high + slope * (ts - a.at)

            # Candle patterns are laid out on the times of the candle opens.
            # On 5m, project that line to the time of the closing observation.
            line_now, line_before = line(at), line(at - M5)
            if not (prior.close <= line_before * (1 + rules.breakout_buffer)
                    and latest.close > line_now * (1 + rules.breakout_buffer)):
                continue
            if any(bar.close > line(bar.at) * (1 + rules.line_tolerance)
                   for bar in bars15[first + 1:] if bar.at + M15 <= latest.at):
                continue
            impulse_basis = min(bar.low for bar in bars15[first - 7:first + 1])
            impulse = a.high / impulse_basis - 1
            if impulse < rules.minimum_impulse:
                found = "impulse_too_small"
                continue
            usual = median(bar.volume for bar in bars15[first - 24:first - 4])
            spike = max(bar.volume for bar in bars15[first - 4:first + 1]) / usual if usual else 0
            if spike < rules.volume_spike:
                found = "volume_spike_missing"
                continue
            relation = btc_correlation(bars15, btc15, rules.correlation_bars, cutoff)
            if relation is None:
                return None, "btc_history_gap"
            if relation > rules.max_btc_correlation:
                return None, "btc_correlation_high"
            recent_lows = [bar.low for bar in bars5[-7:-1] if bar.at >= b.at + M15]
            if len(recent_lows) < 2:
                return None, "no_local_stop"
            stop = min(recent_lows)
            target = a.high * (1 - rules.target_buffer)
            if not 0 < stop < latest.close < target:
                return None, "no_room_to_target"
            return Setup(symbol, at, a.at, a.high, b.at, b.high, line_now, stop, target, latest.close,
                         spike, relation, impulse, context.change, context.turnover), ""
    return None, found


@dataclass(frozen=True)
class Quote:
    at: int
    bid: float
    ask: float
    next_funding: int
    ask_size: float | None = None

    @classmethod
    def from_row(cls, at, row):
        size = row.get("ask1Size")
        return cls(at, float(row["bid1Price"]), float(row["ask1Price"]), int(row["nextFundingTime"]),
                   float(size) if size else None)

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


@dataclass(frozen=True)
class Plan:
    setup_key: str
    symbol: str
    opened_at: int
    deadline: int
    entry_mid: float
    entry: float
    stop: float
    target: float
    quantity: float
    risk: float
    projected_win: float

    @property
    def position(self):
        return self.quantity * self.entry


def net_unit(entry, exit_price, rate):
    return exit_price - entry - (entry + exit_price) * rate


def executable(bid, rules):
    return bid * (1 - rules.slippage_bps / 10_000)


def make_plan(setup, quote, instrument, rules, equity):
    until = quote.at + rules.max_minutes * 60_000
    if quote.next_funding <= until:
        return None, "funding_window"
    if not (0 < quote.bid <= quote.ask and isfinite(quote.mid)):
        return None, "invalid_quote"
    if (quote.ask - quote.bid) / quote.mid * 10_000 > rules.max_spread_bps:
        return None, "spread_too_wide"
    if quote.mid <= setup.line or abs(quote.mid / setup.signal_close - 1) * 10_000 > rules.max_entry_drift_bps:
        return None, "entry_drift"
    entry = quote.ask * (1 + rules.slippage_bps / 10_000)
    stop = floor(setup.stop / instrument.tick + 1e-9) * instrument.tick
    target = floor(setup.target / instrument.tick + 1e-9) * instrument.tick
    if not 0 < stop < quote.bid <= entry < target or until <= quote.at:
        return None, "invalid_levels"
    loss = -net_unit(entry, executable(stop, rules), rules.fee_rate)
    win = net_unit(entry, executable(target, rules), rules.fee_rate)
    if loss <= 0 or win / loss < rules.minimum_net_rr:
        return None, "rr_after_cost"
    # Under the 1% risk budget, the structural stop remains much closer than isolated liquidation.
    if rules.leverage > instrument.maximum_leverage or stop <= entry * (1 - 0.8 / rules.leverage):
        return None, "leverage_or_liquidation_buffer"
    per_unit_margin = entry * (1 / rules.leverage + rules.fee_rate) + target * rules.fee_rate
    amount = min(equity * rules.risk_fraction / loss, equity / per_unit_margin, instrument.maximum_market_qty)
    if quote.ask_size is not None and quote.ask_size > 0:
        amount = min(amount, quote.ask_size)
    quantity = floor(amount / instrument.step + 1e-9) * instrument.step
    if quantity < instrument.minimum_qty or quantity * entry < instrument.minimum_value:
        return None, "too_small_for_exchange"
    return Plan(setup.key, setup.symbol, quote.at, until, quote.mid, entry, stop, target, quantity,
                quantity * loss, quantity * win), ""
