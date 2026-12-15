"""Calibrate target reach against historical 120-minute stops and exits."""

from collections import defaultdict
import json
from math import ceil
from pathlib import Path
import sys

from .engine import Engine, RiskSettings, SYMBOLS
from .market import MarketFeed
from .overnight_score import HORIZON_SECONDS, MINUTE_MS, SPREAD_BPS, group_key, trade_paths, utc
from .strategy import PythonStrategy

TARGET_STEP = 5
TARGET_CAP = 300
MIN_SAMPLE = 40
MIN_HITS = 5
MIN_TARGET_FREQUENCY = 0.10
TARGET_GRID = range(TARGET_STEP, TARGET_CAP + 1, TARGET_STEP)


def excursion(path):
    """Largest executable move before the original stop. A same-bar stop goes first."""
    side, entry = path.side, path.entry
    factor = 1 - side * path.spread_bps / 20_000
    maximum = 0
    exit_quote = path.rows[-1][4] * factor
    for _, opening, high, low, *_ in path.rows:
        adverse, favorable = (low, high) if side > 0 else (high, low)
        if side * (adverse * factor - path.stop) <= 0:
            exit_quote = min(path.stop, opening * factor) if side > 0 else max(path.stop, opening * factor)
            break
        maximum = max(maximum, side * (favorable * factor / entry - 1) * 10_000)
    return maximum, exit_quote


def realized_bps(path, exit_quote):
    fill = exit_quote * (1 - path.side * path.slippage)
    return (path.side * (fill - path.entry) - path.fee * (path.entry + fill)) / path.entry * 10_000


class TargetScore:
    def __init__(self, document, risk=None, *, reachability_only=False):
        self.groups = document["target_groups"]
        self.trained_until = document["trained_until"]
        settings = risk or RiskSettings()
        self.fee = float(settings.fee_rate)
        self.slippage = float(settings.slippage_rate)
        self.reachability_only = reachability_only

    def estimate(self, base, detail, target_bps, spread):
        bucket = ceil(target_bps / TARGET_STEP) * TARGET_STEP
        group = self.groups.get(detail)
        key = detail if group is not None and group["samples"] >= MIN_SAMPLE else base
        group = self.groups.get(key)
        result = {"accepted": False, "group": key,
                  "sample": 0, "target_hits": 0, "historical_target_rate": None, "estimated_net_bps": None,
                  "required_move_bps": round(target_bps, 3), "benchmark_move_bps": bucket,
                  "trained_until": self.trained_until}
        if group is None or group["samples"] < MIN_SAMPLE or not TARGET_STEP <= bucket <= TARGET_CAP:
            return {**result, "reason": "Мало сопоставимых случаев для проверки расстояния до цели"}
        hits, normalized = group["targets"][str(bucket)]
        samples = group["samples"]
        normalized -= max(0, spread - SPREAD_BPS)
        frequent = hits >= MIN_HITS and hits / samples >= MIN_TARGET_FREQUENCY
        accepted = frequent and (self.reachability_only or normalized > 0)
        if not frequent:
            reason = "На истории нужное движение слишком редко доходило до цели"
        elif not self.reachability_only and normalized <= 0:
            reason = "На похожих сделках средний результат после издержек не выше нуля"
        elif self.reachability_only:
            reason = "На истории похожие движения доходили до цели достаточно часто для виртуальной проверки"
        else:
            reason = "Цель достижима на похожих сделках, исторический средний результат положительный"
        return {**result, "accepted": accepted, "reason": reason, "sample": samples,
                "target_hits": hits, "historical_target_rate": round(hits / samples, 4),
                "estimated_net_bps": round(normalized, 3)}

    def __call__(self, symbol, fields):
        ctx, action = fields["knowledge_context"], fields["action"]
        notional = fields["notional_usdt"]
        entry = notional / fields["quantity"]
        direction = 1 if action == "LONG" else -1
        risk = fields["risk_usdt"] / notional * 10_000
        base, detail = group_key(symbol, ctx, action, risk)
        move = direction * (fields["take_profit"] / entry - 1) * 10_000
        grade = self.estimate(base, detail, move, fields["live_spread_bps"])
        estimated = grade["estimated_net_bps"]
        grade["estimated_net_usdt"] = round(notional * estimated / 10_000, 6) if estimated is not None else 0
        relative_fill = fields["take_profit"] / entry * (1 - direction * self.slippage)
        grade["planned_net_at_target_usdt"] = round(
            notional * (direction * (relative_fill - 1) - self.fee * (1 + relative_fill)), 6,
        )
        grade["modeled_roundtrip_cost_usdt"] = round(
            notional * (2 * (self.fee + self.slippage) + fields["live_spread_bps"] / 10_000), 6,
        )
        return grade


def collect(paths):
    groups = defaultdict(list)
    last_entered = defaultdict(int)
    for path in paths:
        if path.at < last_entered[path.base] + HORIZON_SECONDS * 1000:
            continue
        last_entered[path.base] = path.at
        maximum, fallback = excursion(path)
        groups[path.base].append((path, maximum, fallback))
        groups[path.fine].append((path, maximum, fallback))
    output = {}
    for key, rows in groups.items():
        levels = {}
        for limit in TARGET_GRID:
            hits, total = 0, 0.0
            for path, maximum, fallback in rows:
                hit = maximum >= limit
                hits += hit
                target = path.entry * (1 + path.side * limit / 10_000)
                total += realized_bps(path, target if hit else fallback)
            levels[str(limit)] = [hits, round(total / len(rows), 6)]
        output[key] = {"samples": len(rows), "targets": levels}
    return output


def calibrate(directory):
    planner = Engine(MarketFeed(), ":memory:")
    strategy = PythonStrategy()
    try:
        paths = sorted((path for symbol in SYMBOLS for path in trade_paths(directory, symbol, strategy, planner)),
                       key=lambda path: (path.at, path.base))
    finally:
        planner.close()
    first, last = paths[0].at, paths[-1].at
    day_ms = 1440 * MINUTE_MS
    split = (first + (last - first) * 4 // 5) // day_ms * day_ms
    training = [path for path in paths if path.at + HORIZON_SECONDS * 1000 < split]
    testing = [path for path in paths if path.at >= split]
    document = {"version": "profit-target-score-v1", "trained_until": utc(split),
                "last_signal_at": utc(last), "training_signals": len(training), "holdout_signals": len(testing),
                "target_groups": collect(training), "source": "https://bybit-exchange.github.io/docs/v5/market/kline"}
    document["holdout_approximation"] = {
        "positive_mean": approximate_holdout(testing, TargetScore(document)),
        "target_reach": approximate_holdout(testing, TargetScore(document, reachability_only=True)),
    }
    return document


def approximate_holdout(paths, model):
    selected, reached, total = 0, 0, 0.0
    sample_notional, target_usdt = 470, 3
    costs = 2 * (model.fee + model.slippage) * 10_000 + SPREAD_BPS
    next_at = 0
    for path in paths:
        if path.at < next_at:
            continue
        limit = max(path.side * (path.target / path.entry - 1) * 10_000,
                    target_usdt / sample_notional * 10_000 + costs)
        if not model.estimate(path.base, path.fine, limit, SPREAD_BPS)["accepted"]:
            continue
        # Reserve the full window when comparing admission rates.
        next_at = path.at + HORIZON_SECONDS * 1000
        maximum, fallback = excursion(path)
        hit = maximum >= limit
        target = path.entry * (1 + path.side * limit / 10_000)
        selected += 1
        reached += hit
        total += realized_bps(path, target if hit else fallback) * sample_notional / 10_000
    return {"fixed_notional_usdt": sample_notional, "target_usdt": target_usdt, "admitted": selected,
            "target_reached": reached, "net_usdt": round(total, 6)}


if __name__ == "__main__":
    directory, output = map(Path, sys.argv[1:])
    report = calibrate(directory)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print({key: report[key] for key in ("training_signals", "holdout_signals", "holdout_approximation")})
