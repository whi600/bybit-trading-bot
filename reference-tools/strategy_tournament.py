"""Compare five-minute Python entries with comparable fills and multiple reward targets."""

from argparse import ArgumentParser
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
import gzip
import json
from pathlib import Path
from statistics import mean

from replay_python_rules import Engine, MAX_QUOTE_AGE_MS, PROJECT, RiskSettings, STEP, SYMBOLS, candles, price, quotes, timestamp
from strategy_signals import NAMES, candidates

ROOT = PROJECT / "data" / "python-rules"
RESULT = ROOT / "strategy-search"
FUNDING = RESULT / "funding.json"
DELAY_MS = 2_000
BLOCK = 256
PERIODS = {
    "early": ("2026-10-13", "2026-11-03"),
    "later_a": ("2026-11-03", "2026-11-12"),
    "later_b": ("2026-11-12", "2026-11-23"),
}


@dataclass(frozen=True)
class Profile:
    name: str
    reward_ratio: str
    stop_atr: float
    stop_floor: float = .0025
    minimum_atr_ratio: float = 0.
    target_usdt: str | None = None


PROFILES = (
    Profile("3:1", "3", 1.0),
    Profile("1:1", "1", 1.0),
    Profile("1:2", ".5", 1.25),
    Profile("1:3", str(Decimal(1) / 3), 1.5),
)
FOLLOWUP_PROFILES = (
    Profile("first_net_0.25", ".05", 1.5, stop_floor=.005, target_usdt=".25"),
    Profile("first_net_0.75", ".05", 1.0, target_usdt=".75"),
    Profile("3:1_volatility", "3", 1.0, minimum_atr_ratio=.003),
    Profile("1:2_volatility", ".5", 1.25, minimum_atr_ratio=.003),
)


class Tape:
    def __init__(self, rows):
        self.times, self.bids, self.asks = array("q"), array("d"), array("d")
        gaps = []
        for t, _, bid, ask in rows:
            if self.times and t <= self.times[-1]:
                raise ValueError("Нарушен порядок котировок")
            if self.times and t - self.times[-1] > MAX_QUOTE_AGE_MS:
                gaps.append(len(self.times))
            self.times.append(t)
            self.bids.append(bid)
            self.asks.append(ask)
        self.gaps = gaps
        self.bid_extrema = self._extrema(self.bids)
        self.ask_extrema = self._extrema(self.asks)

    @staticmethod
    def _extrema(values):
        result = []
        for start in range(0, len(values), BLOCK):
            chunk = values[start:start + BLOCK]
            result.append((min(chunk), max(chunk)))
        return result

    def exit_index(self, start, side, stop, target):
        marks, limits = (self.bids, self.bid_extrema) if side > 0 else (self.asks, self.ask_extrema)
        lo, hi = sorted((stop, target))
        i = start
        while i < len(marks):
            block = i // BLOCK
            end = min((block + 1) * BLOCK, len(marks))
            smallest, largest = limits[block]
            if smallest <= lo or largest >= hi:
                for j in range(i, end):
                    if marks[j] <= lo or marks[j] >= hi:
                        return j, "SL" if side * (marks[j] - stop) <= 0 else "TP"
            i = end
        return None, "WINDOW_END_MARK"

    def has_gap(self, first, last):
        at = bisect_right(self.gaps, first)
        return at < len(self.gaps) and self.gaps[at] <= last

    def quote(self, i):
        return {"bid": self.bids[i], "ask": self.asks[i]}

    def fill_index(self, signal):
        start = bisect_left(self.times, signal.at)
        if signal.retest:
            if start == len(self.times) or self.times[start] - signal.at > MAX_QUOTE_AGE_MS:
                return None
            touched = False
            until = signal.at + STEP
            for i in range(start, bisect_left(self.times, until)):
                bid, ask = self.bids[i], self.asks[i]
                d = signal.side * ((bid + ask) / 2 - signal.level) / signal.atr
                if d < -.20 or self.has_gap(start, i):
                    return None
                touched |= d <= .15
                protected_quote = bid if signal.side > 0 else ask
                if touched and signal.side * (protected_quote - signal.level) >= .20 * signal.atr:
                    break
            else:
                return None
            ready = self.times[i]
        else:
            ready = signal.at
            until = signal.at + MAX_QUOTE_AGE_MS + 1
        i = bisect_left(self.times, ready + DELAY_MS)
        if i >= len(self.times) or self.times[i] >= min(until, ready + MAX_QUOTE_AGE_MS + 1):
            return None
        bid, ask = self.bids[i], self.asks[i]
        if signal.level is not None:
            executable = bid if signal.side > 0 else ask
            if signal.side * (executable - signal.level) <= 0:
                return None
        if abs((bid + ask) / 2 - signal.price) > max(.65 * signal.atr, signal.price * .00175):
            return None
        return i


class HistoryMarket:
    def health(self):
        return {"source": "historical"}


def result_stats(trades):
    closed = [t for t in trades if not t["gap"] and t["exit"] != "WINDOW_END_MARK"]
    open_marks = [t["net"] for t in trades if not t["gap"] and t["exit"] == "WINDOW_END_MARK"]
    gains = [t["net"] for t in closed if t["net"] > 0]
    losses = [t["net"] for t in closed if t["net"] < 0]
    net = peak = drawdown = 0.0
    for trade in closed:
        net += trade["net"]
        peak = max(peak, net)
        drawdown = max(drawdown, peak - net)
    return {"closed": len(closed), "wins": len(gains), "losses": len(losses),
            "win_rate": len(gains) / len(closed) if closed else None,
            "net": round(net, 6), "net_marked": round(net + sum(open_marks), 6),
            "open": len(open_marks), "gapped": sum(t["gap"] for t in trades), "drawdown": round(drawdown, 6),
            "profit_factor": round(sum(gains) / -sum(losses), 4) if losses else None,
            "average_win": round(mean(gains), 6) if gains else None,
            "average_loss": round(mean(losses), 6) if losses else None,
            "funding": round(sum(t["funding"] for t in closed), 6),
            "exits": dict(Counter(t["exit"] for t in closed))}


def fixed_profit_plan(engine, action, quote, stop, goal):
    risk = engine.risk
    bid, ask, mid = engine._quote_values(quote)
    engine._quote_cost_rate(bid, ask, mid)
    is_long = action == "LONG"
    side = Decimal(1) if is_long else Decimal(-1)
    basis = ask if is_long else bid
    entry = basis * (1 + side * risk.slippage_rate)
    qty = risk.quote_notional / entry
    trigger_quote = bid if is_long else ask
    if side * (trigger_quote - stop) <= 0:
        raise ValueError("Стоп уже пройден")
    stop_fill = stop * (1 - side * risk.slippage_rate)
    loss = qty * (side * (entry - stop_fill) + (entry + stop_fill) * risk.fee_rate)
    if loss > risk.max_trade_loss:
        raise ValueError("Расчётный убыток превышает лимит сделки")
    target_fill = (entry * (1 + side * risk.fee_rate) + side * goal / qty) / (1 - side * risk.fee_rate)
    return entry, stop, target_fill / (1 - side * risk.slippage_rate)


def replay_trade(signal, i, tape, funding, engine, profile, end, *, structural_stop=None):
    """Price a virtual fill and settle at the first stop or target on the executable side."""
    risk = engine.risk
    fill_at = tape.times[i]
    direction = signal.side
    action = "LONG" if direction == 1 else "SHORT"
    quote = tape.quote(i)
    _, _, mid = engine._quote_values(quote)
    if structural_stop is None:
        distance = max(float(mid) * profile.stop_floor, signal.atr * profile.stop_atr)
        structural_stop = float(mid) - direction * distance
        if signal.extreme is not None:
            structural_stop = min(structural_stop, signal.extreme) if direction > 0 else max(structural_stop, signal.extreme)
    try:
        if profile.target_usdt is None:
            levels = engine._plan_levels(action, quote, price(structural_stop))
            entry, _, _ = engine._validate_levels(action, *levels, quote)
            stop, target = levels[-2:]
        else:
            entry, stop, target = fixed_profit_plan(engine, action, quote, price(structural_stop),
                                                    Decimal(profile.target_usdt))
    except (ArithmeticError, ValueError):
        return None
    stop, target = float(stop), float(target)
    j, outcome = tape.exit_index(i + 1, direction, stop, target)
    closed = j is not None
    j = j if closed else len(tape.times) - 1
    settled_at = tape.times[j]
    quantity = risk.quote_notional / entry
    terms = {"action": action, "entry_price": entry, "entry_mid": mid, "quantity": quantity,
             "fees": risk.quote_notional * risk.fee_rate, "fee_rate": risk.fee_rate,
             "slippage_rate": risk.slippage_rate, "slippage_cost": Decimal(0), "spread_cost": Decimal(0)}
    amounts = engine._exit_amounts(terms, tape.quote(j))
    funding_times, funding_sums = funding
    left, right = bisect_right(funding_times, fill_at), bisect_right(funding_times, settled_at)
    funding_cost = direction * float(quantity) * (funding_sums[right] - funding_sums[left])
    gapped = tape.has_gap(i, j) or (not closed and end - settled_at > MAX_QUOTE_AGE_MS)
    return {"symbol": signal.symbol, "side": action, "signal_at": signal.at,
            "entry_at": fill_at, "exit_at": settled_at, "exit": outcome, "gap": gapped,
            "net": round(float(amounts["pnl_net"]) - funding_cost, 8),
            "funding": round(funding_cost, 8), "stop": stop, "target": target,
            "entry_price": float(entry), "exit_price": float(amounts["exit_price"])}


def simulate(entries, tapes, funding, engine, profile, start, end):
    trades = []
    next_available = start
    counts = Counter()
    for signal, _, i in entries:
        if signal.at < next_available:
            continue
        if signal.atr / signal.price < profile.minimum_atr_ratio:
            counts["volatility_rejected"] += 1
            continue
        counts["considered"] += 1
        if i is None:
            counts["no_fill_quote"] += 1
            continue
        trade = replay_trade(signal, i, tapes[signal.symbol], funding[signal.symbol], engine, profile, end)
        if trade is None:
            counts["rejected_by_risk"] += 1
            continue
        next_available = end if trade["exit"] == "WINDOW_END_MARK" else trade["exit_at"] + 1
        trades.append(trade)
    summary = {**result_stats(trades), **counts, "signals": len(entries),
               "symbols": {s: result_stats([t for t in trades if t["symbol"] == s]) for s in SYMBOLS}}
    return summary, trades


def parse_funding():
    raw = json.loads(FUNDING.read_text(encoding="utf-8"))
    result = {}
    for symbol in SYMBOLS:
        times, cumulative = [], [0.]
        for t, rate, mark in raw[symbol]:
            if times and t - times[-1] != 8 * 3600_000:
                raise ValueError("Отсутствуют ставки funding у " + symbol)
            times.append(t)
            cumulative.append(cumulative[-1] + mark * rate)
        result[symbol] = times, cumulative
    return result


def recorded(bars):
    with gzip.open(ROOT / "followup-recorded.json.gz", "rt", encoding="utf-8") as stream:
        data = json.load(stream)
    start, end = (int(datetime.fromisoformat(data[name]).timestamp() * 1000) for name in ("from", "until"))
    for symbol, at, opening, high, low, close, vol in data["bars"]:
        bars[symbol][at] = {"time": at, "open": float(opening), "high": float(high), "low": float(low),
                            "close": float(close), "volume": float(vol), "confirmed": True}
    return data, start, end


def cached_entries(entries, tapes, start, end):
    fills = {}
    ready = {}
    for family, signals in entries.items():
        valid = []
        for signal in signals:
            if not start <= signal.at < end:
                continue
            if signal not in fills:
                fills[signal] = tapes[signal.symbol].fill_index(signal)
            i = fills[signal]
            valid.append((signal, None if i is None else tapes[signal.symbol].times[i], i))
        ready[family] = sorted(valid, key=lambda item: (item[1] if item[1] is not None else item[0].at,
                                                        item[0].symbol))
    return ready


def run_period(label, start, end, streams, entries, funding, profiles, *, configurations=None):
    for symbol, (times, _) in funding.items():
        if times[0] > start or times[-1] + 8 * 3600_000 < end:
            raise ValueError("Funding не покрывает период " + label + " " + symbol)
    tapes = {s: Tape(streams[s]) for s in SYMBOLS}
    for s in SYMBOLS:
        if not tapes[s].times:
            raise ValueError("Пустой поток котировок " + s)
    ready = cached_entries(entries, tapes, start, end)
    result, all_trades = {}, {}
    for slip in (1, 2):
        subset = {}
        if configurations is None:
            families = {p.name: tuple(NAMES) for p in profiles}
        else:
            families = defaultdict(list)
            for key in configurations:
                family, profile = key.split("/")
                families[profile].append(family)
        for profile in profiles:
            if profile.name not in families:
                continue
            risk = RiskSettings(slippage_bps=Decimal(slip), min_net_reward_risk=Decimal(profile.reward_ratio))
            engine = Engine(HistoryMarket(), ":memory:", risk=risk)
            try:
                for family in families[profile.name]:
                    key = f"{family}/{profile.name}"
                    summary, trades = simulate(ready[family], tapes, funding, engine, profile, start, end)
                    subset[key] = summary
                    if configurations is not None:
                        all_trades.setdefault(str(slip), {})[key] = trades
            finally:
                engine.close()
        result[str(slip)] = subset
    print(label, {s: len(tapes[s].times) for s in SYMBOLS},
          "configurations", len(result["1"]),
          "max net", max((v["net_marked"], k) for k, v in result["1"].items()), flush=True)
    return {"from": start, "until": end, "quotes": {s: len(tapes[s].times) for s in SYMBOLS},
            "results": result, **({"trades": all_trades} if all_trades else {})}


def select(early):
    basic, stress = early["results"]["1"], early["results"]["2"]
    eligible = [k for k, row in basic.items() if row["closed"] >= 40]
    if not eligible:
        raise ValueError("Слишком мало сделок для выбора")
    score = lambda k: min(basic[k]["net_marked"], stress[k]["net_marked"])
    target = [k for k in eligible if basic[k]["win_rate"] >= .70 and stress[k]["win_rate"] is not None
              and stress[k]["win_rate"] >= .70 and score(k) > 0]
    return {
        "net_leader": max(eligible, key=score),
        "win_rate_leader": max(eligible, key=lambda k: (basic[k]["win_rate"], score(k))),
        "net_leader_3_to_1": max((k for k in eligible if k.split("/")[1] in ("3:1", "3:1_volatility")),
                                default=None, key=score),
        "target_70_profitable": max(target, key=score) if target else None,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--followup", action="store_true", help="test early profit exits and volatility filters")
    args = parser.parse_args()
    output = args.output or RESULT / ("followup-results.json" if args.followup else "results.json")
    profiles = FOLLOWUP_PROFILES if args.followup else PROFILES
    output.parent.mkdir(parents=True, exist_ok=True)
    bars = {s: candles(s) for s in SYMBOLS}
    latest, last_start, last_end = recorded(bars)
    entries = candidates(bars)
    funding = parse_funding()
    result = {"strategies": NAMES, "profiles": [asdict(p) for p in profiles],
              "assumptions": {"notional_usdt": 1000, "fee_bps_per_side": 5.5, "slippage_bps_per_side": [1, 2],
                              "signal_interval_minutes": 5, "entry_delay_ms": DELAY_MS,
                              "max_open_positions": 1, "maximum_planned_loss_usdt": 20,
                              "funding": "Bybit rates times funding mark",
                              "target": "mark remaining position at boundary, otherwise exit at stop or target",
                              "includes_only_closed_ohlcv": True,
                              "quote_gaps_over_10s_excluded": True,
                              "past_project_archives_reused": True},
              "periods": {}}
    for label, days in PERIODS.items():
        a, b = map(date.fromisoformat, days)
        streams = {s: quotes(s, a, b) for s in SYMBOLS}
        result["periods"][label] = run_period(label, timestamp(a), timestamp(b), streams, entries, funding, profiles)
        if label == "early":
            result["locked"] = select(result["periods"]["early"])
            (output.parent / (output.stem + "-locked.json")).write_text(
                json.dumps(result["locked"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print("Locked selection", result["locked"], flush=True)
    outcome = result["periods"]
    locked = [k for k in dict.fromkeys(result["locked"].values()) if k]
    held_out = outcome["later_a"]["results"]["1"]
    empirical = max(held_out, key=lambda k: sum(outcome[t]["results"]["1"][k]["net_marked"]
                                              for t in ("later_a", "later_b")))
    latest_keys = [*dict.fromkeys([*locked, empirical])]
    fresh_streams = {s: [(a, symbol, b, c) for a, symbol, b, c in latest["quotes"] if symbol == s]
                     for s in SYMBOLS}
    outcome["recorded"] = run_period("recorded", last_start, last_end, fresh_streams, entries, funding, profiles,
                                    configurations=latest_keys)
    result["exploratory_best_later_net"] = empirical
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
