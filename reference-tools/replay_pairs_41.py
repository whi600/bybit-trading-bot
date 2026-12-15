"""Compare #41 exit rules on aligned BTC/ETH Bybit perpetuals."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import date
from math import ceil, log
from statistics import mean, median

import json

from replay_catalog import FEE, NOTIONAL, ORIGIN, ROOT, load, metrics
from replay_catalog_portfolios import HOUR, MINUTE, SYMBOLS, concurrent_bars, leg

HISTORY = 72
ENTRY_Z = 2.0
EXIT_Z = 0.25
STOP_Z = 4.0
PROFILES = {"24h": 24, "48h": 48, "96h": 96, "uncapped": None, "half-life-2x": 2, "half-life-4x": 4}
WINDOWS = {
    "selection": ("2026-07-01", "2026-08-15"),
    "new_holdout": ("2026-08-15", "2026-09-24"),
    "old_early": ("2026-09-24", "2026-10-24"),
    "old_late": ("2026-10-24", "2026-11-24"),
    "old_late_a": ("2026-10-24", "2026-11-08"),
    "old_late_b": ("2026-11-08", "2026-11-24"),
    "continuous": ("2026-07-01", "2026-11-24"),
}
LOCAL_DELAY_WINDOWS = ("old_early", "old_late")


def timestamp(day):
    return (date.fromisoformat(day) - ORIGIN).days * 24 * HOUR


def slope(x, y):
    center_x, center_y = mean(x), mean(y)
    variance = sum((value - center_x) ** 2 for value in x)
    if variance:
        return sum((a - center_x) * (b - center_y) for a, b in zip(x, y)) / variance
    return None


def spread_score(btc, eth, last, beta):
    residual = [a - beta * b for a, b in zip(btc, eth)]
    center = mean(residual)
    scale = (sum((value - center) ** 2 for value in residual) / HISTORY) ** 0.5
    last_btc, last_eth = last
    z = (last_btc - beta * last_eth - center) / scale if scale else None
    return z, residual


class Funding:
    def __init__(self, rows, marks):
        self.times = []
        self.sums = [0.0]
        first, last = min(marks), max(marks)
        for at, rate in rows:
            if at < first or at > last:
                continue
            if self.times and at <= self.times[-1]:
                raise ValueError("Funding timestamps must be sorted and unique")
            self.times.append(at)
            self.sums.append(self.sums[-1] + marks[at] * rate)

    def paid(self, enter, exit, quantity, side):
        left, right = (bisect_right(self.times, at) for at in (enter, exit))
        return quantity * side * (self.sums[right] - self.sums[left])


@dataclass(frozen=True)
class Position:
    at: int
    btc: float
    eth: float
    side: int
    beta: float
    entry_z: float
    cap_hours: int | None


class PairsReplay:
    def __init__(self):
        marks = [load(f"pairs41-{symbol}-mark-60") for symbol in SYMBOLS]
        traded = [load(f"pairs41-{symbol}-linear-60") for symbol in SYMBOLS]
        self.funding = [Funding(load(f"pairs41-{symbol}-funding"), {row[0] + HOUR: row[4] for row in rows})
                        for symbol, rows in zip(SYMBOLS, marks)]
        self.log_closes = [(log(btc[4]), log(eth[4])) for _, btc, eth in concurrent_bars(*marks)]
        self.bars = concurrent_bars(*traded)
        if not all([row[0] for row in series] == [row[0] for row in self.bars] for series in marks + traded):
            raise ValueError("Mark and trading candles must have the same timestamps")
        if any(b[0] - a[0] != HOUR for a, b in zip(self.bars, self.bars[1:])):
            raise ValueError("Expected contiguous hourly candles")
        self.hour_indices = {row[0]: index for index, row in enumerate(self.bars)}
        self.minute_open = [{row[0]: row[1] for row in load(f"{symbol}-linear-1") if row[0] % HOUR == MINUTE}
                            for symbol in SYMBOLS]
        self.history = {}
        for index in range(HISTORY + 1, len(self.bars)):
            prior = self.log_closes[index - HISTORY - 1:index - 1]
            btc, eth = zip(*prior)
            self.history[index] = (btc, eth, slope(eth, btc))

    def runoff(self, pos, at, btc_price, eth_price, z, reason, slip):
        stake = NOTIONAL / (1 + pos.beta)
        a, qty_a = leg(pos.btc, btc_price, stake, pos.side, slip, FEE)
        b, qty_b = leg(pos.eth, eth_price, stake * pos.beta, -pos.side, slip, FEE)
        funding = (self.funding[0].paid(pos.at, at, qty_a, pos.side)
                   + self.funding[1].paid(pos.at, at, qty_b, -pos.side))
        gross = (btc_price - pos.btc) * qty_a * pos.side - (eth_price - pos.eth) * qty_b * pos.side
        return {"entered": pos.at, "exit": at, "net": a + b - funding, "raw_price_pnl": gross,
                "funding_paid": funding, "execution_and_fees": gross - a - b,
                "reason": reason, "hours": (at - pos.at) / HOUR, "beta": pos.beta, "btc_side": pos.side,
                "entry_z": pos.entry_z, "exit_z": z, "cap_hours": pos.cap_hours}

    def run(self, start, end, profile, slip, *, delay=0):
        trades = []
        position = None
        next_bar = self.hour_indices.get(end, len(self.bars))
        for index in range(self.hour_indices[start], next_bar):
            t, btc_trade, eth_trade = self.bars[index]
            at = t + delay
            btc, eth, fit = self.history[index]
            beta = position.beta if position else fit
            if beta is None or not 0.2 <= beta <= 4:
                continue
            z, residual = spread_score(btc, eth, self.log_closes[index - 1], beta)
            if z is None:
                continue
            if delay:
                price_a, price_b = [opening[at] for opening in self.minute_open]
            else:
                price_a, price_b = btc_trade[1], eth_trade[1]
            if not position:
                if abs(z) >= ENTRY_Z:
                    cap = PROFILES[profile]
                    if profile.startswith("half-life"):
                        decay = slope(residual[:-1], residual[1:])
                        cap = ceil(cap * log(0.5) / log(decay)) if decay is not None and 0 < decay < 1 else None
                    position = Position(at, price_a, price_b, -1 if z > 0 else 1, beta, z, cap)
                continue
            signed_z = position.side * z
            if signed_z >= -EXIT_Z:
                reason = "converged"
            elif signed_z <= -STOP_Z:
                reason = "spread_stop"
            elif position.cap_hours is not None and at - position.at >= position.cap_hours * HOUR:
                reason = "timer"
            else:
                continue
            trades.append(self.runoff(position, at, price_a, price_b, z, reason, slip))
            position = None

        if position:
            _, final_a, final_b = self.bars[next_bar - 1]
            trades.append(self.runoff(position, end, final_a[4], final_b[4], None, "mark", slip))
        return trades


def summarize(trades):
    closed = [trade for trade in trades if trade["reason"] != "mark"]
    durations = sorted(trade["hours"] for trade in closed)
    reasons = {}
    for reason, count in Counter(trade["reason"] for trade in closed).items():
        outcomes = [trade for trade in closed if trade["reason"] == reason]
        reasons[reason] = {"n": count, "wins": sum(trade["net"] > 0 for trade in outcomes),
                           "net": round(sum(trade["net"] for trade in outcomes), 6)}
    stats = metrics([(trade["exit"], trade["net"], trade["reason"], trade["hours"] * 60) for trade in trades])
    return {**stats, "median_hours": median(durations) if durations else None,
            "median_win_hours": median([trade["hours"] for trade in closed if trade["net"] > 0]) if stats["wins"] else None,
            "p90_hours": durations[ceil(len(durations) * 0.9) - 1] if durations else None,
            "longest_hours": max(durations, default=None), "by_exit": reasons,
            **{field: round(sum(trade[field] for trade in trades), 6)
               for field in ("raw_price_pnl", "funding_paid", "execution_and_fees")}}


def main():
    replay = PairsReplay()
    cases = {}
    journal = {}
    for delay in (0, MINUTE):
        for window, bounds in WINDOWS.items():
            if delay and window not in LOCAL_DELAY_WINDOWS:
                continue
            key = window if not delay else f"{window}_delay_1m"
            cases[key] = {}
            journal[key] = {}
            start, end = map(timestamp, bounds)
            for profile in PROFILES:
                outcomes = {slip: replay.run(start, end, profile, slip, delay=delay) for slip in (1, 2)}
                cases[key][profile] = {slip: summarize(trades) for slip, trades in outcomes.items()}
                journal[key][profile] = outcomes
    chosen = max(PROFILES, key=lambda profile: min(cases["selection"][profile][slip]["net_marked"] for slip in (1, 2)))
    for name, content in (("pairs-41.json", {"windows": WINDOWS, "hours_loaded": len(replay.bars),
                                            "selection_profile": chosen, "cases": cases}),
                          ("pairs-41-trades.json", journal)):
        (ROOT / name).write_text(json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
