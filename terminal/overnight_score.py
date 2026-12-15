"""Score 3:1 setups against earlier, cost-adjusted Bybit candles."""

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import gzip
import json
from pathlib import Path
from statistics import mean
import sys

from .engine import Engine, SYMBOLS
from .market import MarketFeed
from .strategy import PythonStrategy

HORIZON_MINUTES = 120
HORIZON_SECONDS = HORIZON_MINUTES * 60
MINUTE_MS = 60_000
SPREAD_BPS = 1
HALF_SPREAD = SPREAD_BPS / 20_000
BASE_MINIMUM = 30
SHRINKAGE = 30


def group_key(symbol, context, action, risk_bps):
    base = f"{symbol}/{context['scenario']}/{action}"
    values = context["factors"]
    fine = f"{int(values['volume_above_1_5'])}:{int(values['aligned_prior_move'])}:{int(risk_bps >= 30)}"
    return base, f"{base}/{fine}"


class Scorebook:
    def __init__(self, document):
        self.groups = document["groups"]
        self.trained_until = document["trained_until"]

    def grade(self, base, fine, spread_bps=SPREAD_BPS):
        main = self.groups.get(base, {"n": 0, "mean_bps": 0})
        detail = self.groups.get(fine, {"n": 0, "mean_bps": 0})
        prior = main["mean_bps"] * main["n"] / (main["n"] + SHRINKAGE)
        score = (detail["mean_bps"] * detail["n"] + prior * SHRINKAGE) / (detail["n"] + SHRINKAGE)
        score -= max(0, spread_bps - SPREAD_BPS)
        return score, main["n"], detail["n"]

    def __call__(self, symbol, fields):
        ctx = fields["knowledge_context"]
        risk_bps = fields["risk_usdt"] / fields["notional_usdt"] * 10_000
        base, fine = group_key(symbol, ctx, fields["action"], risk_bps)
        score, n, fine_n = self.grade(base, fine, fields["live_spread_bps"])
        accepted = n >= BASE_MINIMUM and score > 0
        reason = ("Положительная историческая оценка после издержек" if accepted else
                  "Мало сопоставимых исторических сигналов" if n < BASE_MINIMUM else
                  "Историческая оценка после издержек не выше нуля")
        return {"accepted": accepted, "reason": reason, "group": fine, "trained_until": self.trained_until,
                "base_sample": n, "matched_sample": fine_n, "estimated_net_bps": round(score, 3),
                "estimated_net_usdt": round(score * fields["notional_usdt"] / 10_000, 6),
                "planned_risk_bps": round(risk_bps, 3), "entry_spread_bps": fields["live_spread_bps"]}


@dataclass(frozen=True)
class Observation:
    at: int
    closed_at: int
    base: str
    fine: str
    net_bps: float
    outcome: str


@dataclass(frozen=True)
class TradePath:
    at: int
    base: str
    fine: str
    rows: list
    entry: float
    stop: float
    target: float
    side: int
    fee: float
    slippage: float
    spread_bps: float
    risk_bps: float
    boundary: float
    typical_range: float


def archive(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def five_minute_bars(rows):
    by_time = {row[0]: row for row in rows}
    first, last = rows[0][0], rows[-1][0]
    step = 5 * MINUTE_MS
    bars = {}
    for at in range(-(-first // step) * step, last + 1, step):
        minute = [by_time.get(ts) for ts in range(at, at + step, MINUTE_MS)]
        if any(row is None for row in minute):
            continue
        bars[at] = dict(time=at, open=minute[0][1], high=max(row[2] for row in minute),
                        low=min(row[3] for row in minute), close=minute[-1][4],
                        volume=sum(row[5] for row in minute), confirmed=True)
    return bars


def simulate(rows, entry, stop, target, side, fee, slippage, *, spread_bps=SPREAD_BPS):
    quoted = 1 - side * spread_bps / 20_000
    exit_reference, end, outcome = rows[-1][4] * quoted, rows[-1][0] + MINUTE_MS, "TIME"
    for at, opening, high, low, *_ in rows:
        adverse, favorable = (low, high) if side > 0 else (high, low)
        if side * (adverse * quoted - stop) <= 0:
            exit_reference = min(stop, opening * quoted) if side > 0 else max(stop, opening * quoted)
            end, outcome = at + MINUTE_MS, "SL"
            break
        if side * (favorable * quoted - target) >= 0:
            exit_reference, end, outcome = target, at + MINUTE_MS, "TP"
            break
    exit_price = exit_reference * (1 - side * slippage)
    net_bps = (side * (exit_price - entry) - fee * (entry + exit_price)) / entry * 10_000
    return end, outcome, net_bps


def trade_paths(directory, symbol, strategy, planner, *, spread_bps=SPREAD_BPS):
    paths = [directory / f"pairs41-jul-sep-{symbol}-linear-1.json.gz",
             directory / f"{symbol}-linear-1.json.gz"]
    minute = {row[0]: row for path in paths for row in archive(path)}
    funding = sorted({row[0] for prefix in ("", "pairs41-")
                      for row in archive(directory / f"{prefix}{symbol}-funding.json.gz")})
    rows = sorted(minute.values())
    bars = five_minute_bars(rows)
    step = 5 * MINUTE_MS
    fee, slippage = float(planner.risk.fee_rate), float(planner.risk.slippage_rate)
    half_spread = spread_bps / 20_000
    for at in bars:
        horizon = at + HORIZON_SECONDS * 1_000
        if horizon > rows[-1][0] + MINUTE_MS or at not in minute:
            continue
        funding_index = bisect_left(funding, at)
        if funding_index == len(funding) or funding[funding_index] <= horizon:
            continue
        history = [bars.get(ts) for ts in range(at - strategy.window_size * step, at, step)]
        if any(bar is None for bar in history):
            continue
        setup, _ = strategy.classify(history, at)
        if setup is None:
            continue
        opening = minute[at][1]
        bid, ask = opening * (1 - half_spread), opening * (1 + half_spread)
        decision = strategy.confirm(setup, {"fresh": True, "snapshot_at_ms": at, "bid": bid, "ask": ask})
        if decision.action == "WAIT":
            continue
        quote = {"bid": bid, "ask": ask}
        try:
            low, high, stop, target = planner._plan_levels(decision.action, quote, Decimal(str(setup.stop)))
        except ValueError:
            continue
        side = setup.direction
        entry = (ask if side > 0 else bid) * (1 + side * slippage)
        worst = float(high if side > 0 else low)
        risk_bps = side * (worst - float(stop)) / entry * 10_000 + 2 * (fee + slippage) * 10_000 + spread_bps
        future = [minute.get(ts) for ts in range(at, horizon, MINUTE_MS)]
        if any(row is None for row in future):
            continue
        base, fine = group_key(symbol, decision.knowledge_context, decision.action, risk_bps)
        yield TradePath(at, base, fine, future, entry, float(stop), float(target), side, fee, slippage,
                        spread_bps, risk_bps, setup.boundary, setup.typical_range)


def observations(directory, symbol, strategy, planner):
    for path in trade_paths(directory, symbol, strategy, planner):
        end, outcome, net = simulate(path.rows, path.entry, path.stop, path.target,
                                     path.side, path.fee, path.slippage, spread_bps=path.spread_bps)
        yield Observation(path.at, end, path.base, path.fine, net, outcome)


def fit(rows):
    samples = defaultdict(list)
    last_close = defaultdict(int)
    for obs in rows:
        if obs.at < last_close[obs.base]:
            continue
        last_close[obs.base] = obs.closed_at
        samples[obs.base].append(obs.net_bps)
        samples[obs.fine].append(obs.net_bps)
    return {group: {"n": len(values), "mean_bps": mean(values)} for group, values in samples.items()}


def evaluate(rows, scorebook=None):
    selected = []
    closed = 0
    for obs in sorted(rows, key=lambda obs: (obs.at, -scorebook.grade(obs.base, obs.fine)[0] if scorebook else 0,
                                             obs.base)):
        if obs.at < closed:
            continue
        if scorebook:
            prediction, n, _ = scorebook.grade(obs.base, obs.fine)
            if n < BASE_MINIMUM or prediction <= 0:
                continue
        selected.append(obs)
        closed = obs.closed_at
    return {"trades": len(selected), "wins": sum(obs.net_bps > 0 for obs in selected),
            "net_bps_sum": round(sum(obs.net_bps for obs in selected), 2),
            "mean_net_bps": round(mean(obs.net_bps for obs in selected), 3) if selected else None,
            "targets": sum(obs.outcome == "TP" for obs in selected)}


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def calibrate(directory):
    planner = Engine(MarketFeed(), ":memory:")
    strategy = PythonStrategy()
    try:
        rows = sorted((obs for symbol in SYMBOLS for obs in observations(directory, symbol, strategy, planner)),
                      key=lambda obs: (obs.at, obs.base))
    finally:
        planner.close()
    first, last = rows[0].at, rows[-1].at
    split = (first + (last - first) * 4 // 5) // 86_400_000 * 86_400_000
    train = [obs for obs in rows if obs.closed_at < split]
    holdout = [obs for obs in rows if obs.at >= split]
    document = {"version": "bybit-120m-3r-v1", "source": "https://bybit-exchange.github.io/docs/v5/market/kline",
                "first_signal": utc(first), "last_signal": utc(last), "trained_until": utc(split),
                "holdout_until": utc(max(obs.closed_at for obs in holdout)), "training_candidates": len(train),
                "holdout_candidates": len(holdout), "assumed_spread_bps": SPREAD_BPS,
                "groups": fit(train)}
    document["holdout_all"] = evaluate(holdout)
    document["holdout_scored"] = evaluate(holdout, Scorebook(document))
    return document


if __name__ == "__main__":
    directory, output = map(Path, sys.argv[1:])
    document = calibrate(directory)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print({key: document[key] for key in ("training_candidates", "holdout_candidates", "holdout_all", "holdout_scored")})
