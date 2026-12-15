"""Test exit policies on matched entries from Bybit one-minute candles."""

from collections import Counter, defaultdict
import json
from pathlib import Path
from random import Random
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terminal.engine import Engine, RiskSettings, SYMBOLS
from terminal.overnight_score import HORIZON_SECONDS, MINUTE_MS, trade_paths, utc
from terminal.market import MarketFeed
from terminal.protection import RULES, observe, settings
from terminal.strategy import PythonStrategy

DAY_MS = 24 * 60 * MINUTE_MS
SCENARIOS = ("breakout", "failed_breakout")


def replay(path, policy, extra_trail_jump_bps):
    side = path.side
    multiplier = 1 - side * path.spread_bps / 20_000
    costs_bps = 2 * (path.fee + path.slippage) * 10_000 + path.spread_bps
    config = settings(policy, side, path.boundary, path.typical_range, costs_bps, path.entry, path.risk_bps)
    state = {}

    def net(quote):
        exit_price = quote * (1 - side * path.slippage)
        return 10_000 * (side * (exit_price - path.entry) - path.fee * (path.entry + exit_price)) / path.entry

    def step(at, mid):
        return observe(config, state, at, mid, net(mid * multiplier))

    for at, opening, high, low, close, *_ in path.rows:
        open_quote = opening * multiplier
        if side * (open_quote - path.stop) <= 0:
            return at + MINUTE_MS, "SL", net(open_quote)
        if side * (open_quote - path.target) >= 0:
            return at + MINUTE_MS, "TP", net(path.target)
        action = step(at, opening)
        if action:
            return at + MINUTE_MS, action, net(open_quote)
        adverse, favorable = (low, high) if side > 0 else (high, low)
        adverse_quote = adverse * multiplier
        # The within-minute order is unknown. Prioritize adverse outcomes.
        if side * (adverse_quote - path.stop) <= 0:
            return at + MINUTE_MS, "SL", net(path.stop)
        floor = state.get("floor_bps")
        if floor is not None and net(adverse_quote) <= floor:
            return at + MINUTE_MS, "BUFFERED_TRAIL", max(net(adverse_quote), floor - extra_trail_jump_bps)
        if side * (favorable * multiplier - path.target) >= 0:
            return at + MINUTE_MS, "TP", net(path.target)
        step(at + MINUTE_MS - 1, close)
    return path.rows[-1][0] + MINUTE_MS, "TIME", net(path.rows[-1][4] * multiplier)


def statistic(rows, profile):
    paired = [(path, results["fixed"][2], results[profile][2], results[profile][1]) for path, results in rows]
    if not paired:
        return {"n": 0, "gain_bps": 0, "worst_5pct_bps": None, "lower_90_bps": 0}
    n = len(paired)
    exits = Counter(reason for *_, reason in paired)
    baseline = sorted(value for _, value, _, _ in paired)
    adjusted = sorted(value for _, _, value, _ in paired)
    size = max(1, n // 20)
    changes = defaultdict(list)
    for path, b, v, _ in paired:
        changes[path.at // DAY_MS].append(v - b)
    blocks = [(sum(values), len(values)) for values in changes.values()]
    rng = Random(90210)
    means = []
    for _ in range(600):
        draw = rng.choices(blocks, k=len(blocks))
        means.append(sum(total for total, _ in draw) / sum(count for _, count in draw))
    return {"n": n, "days": len(blocks), "mean_bps": round(mean(adjusted), 3),
            "gain_bps": round(mean(adjusted) - mean(baseline), 3),
            "lower_90_bps": round(sorted(means)[len(means) // 10], 3),
            "baseline_worst_5pct_bps": round(mean(baseline[:size]), 3),
            "worst_5pct_bps": round(mean(adjusted[:size]), 3),
            "wins": sum(value > 0 for value in adjusted), "baseline_wins": sum(value > 0 for value in baseline),
            "exits": dict(exits)}


def portfolio(rows, profiles):
    selected = []
    until = 0
    for path, results in rows:
        if path.at < until:
            continue
        profile = profiles.get(path.base.split("/")[1], "fixed")
        until, reason, net = results[profile]
        selected.append((net, reason))
    return {"n": len(selected), "mean_bps": round(mean(net for net, _ in selected), 3),
            "sum_bps": round(sum(net for net, _ in selected), 3),
            "wins": sum(net > 0 for net, _ in selected), "exits": dict(Counter(reason for _, reason in selected))}


def admissible(stats, *, validation):
    return (stats["n"] >= 60 and stats["gain_bps"] > 0
            and stats["worst_5pct_bps"] >= stats["baseline_worst_5pct_bps"] - 0.25
            and (not validation or stats["lower_90_bps"] >= 0))


def safer_tail(stats):
    return (stats["n"] >= 60 and stats["gain_bps"] > 0
            and stats["worst_5pct_bps"] - stats["baseline_worst_5pct_bps"] >= 5)


def load_replays(directory, *, spread, slip, jump):
    strategy = PythonStrategy()
    with_engine = Engine(MarketFeed(), ":memory:", risk=RiskSettings(slippage_bps=slip))
    try:
        paths = [path for symbol in SYMBOLS
                 for path in trade_paths(directory, symbol, strategy, with_engine, spread_bps=spread)]
    finally:
        with_engine.close()
    return [(path, {policy: replay(path, policy, jump) for policy in RULES})
            for path in sorted(paths, key=lambda path: (path.at, path.base))]


def compare(directory):
    base = load_replays(directory, spread=1, slip=1, jump=1)
    stress = load_replays(directory, spread=2, slip=2, jump=3)
    first, last = base[0][0].at, base[-1][0].at
    tune_end = (first + (last - first) // 2) // DAY_MS * DAY_MS
    validate_end = (first + (last - first) * 3 // 4) // DAY_MS * DAY_MS
    horizon = HORIZON_SECONDS * 1000
    groups = {
        "tune": [row for row in base if row[0].at + horizon < tune_end],
        "validation": [row for row in base if tune_end <= row[0].at < validate_end - horizon],
        "holdout": [row for row in base if row[0].at >= validate_end],
        "holdout_cost_stress": [row for row in stress if row[0].at >= validate_end],
    }
    results, chosen, deployed, tail_choice, paper = {}, {}, {}, {}, {}
    for scenario in SCENARIOS:
        results[scenario] = {}
        for segment, rows in groups.items():
            relevant = [row for row in rows if row[0].base.split("/")[1] == scenario]
            results[scenario][segment] = {profile: statistic(relevant, profile) for profile in RULES}
        tuning = results[scenario]["tune"]
        contenders = [profile for profile, stats in tuning.items() if admissible(stats, validation=False)]
        best = max(contenders, key=lambda profile: tuning[profile]["gain_bps"], default="fixed")
        chosen[scenario] = best
        deployed[scenario] = (best if all(admissible(results[scenario][segment][best], validation=True)
                                        for segment in ("validation", "holdout", "holdout_cost_stress")) else "fixed")
        validation = results[scenario]["validation"]
        candidates = [name for name in RULES if all(safer_tail(stage[name]) for stage in (tuning, validation))]
        candidate = max(candidates, key=lambda name: validation[name]["gain_bps"], default="fixed")
        tail_choice[scenario] = candidate
        paper[scenario] = (candidate if all(safer_tail(results[scenario][segment][candidate])
                                            for segment in ("holdout", "holdout_cost_stress")) else "fixed")
    return {
        "version": "bybit-protection-v1", "source": "https://bybit-exchange.github.io/docs/v5/market/kline",
        "first_signal": utc(first), "tune_until": utc(tune_end), "validation_until": utc(validate_end),
        "last_signal": utc(last), "candidates": len(RULES), "picked_in_tune": chosen, "profiles": deployed,
        "tail_risk_paper_candidates": tail_choice, "paper_profiles": paper,
        "stress": {"spread_bps": 2, "slippage_bps_per_side": 2, "extra_trail_jump_bps": 3},
        "ordinary": {"spread_bps": 1, "slippage_bps_per_side": 1, "extra_trail_jump_bps": 1},
        "results": results,
        "portfolio_holdout": {label: {"fixed": portfolio(groups[label], {}),
                                     "selected": portfolio(groups[label], deployed),
                                     "paper": portfolio(groups[label], paper)}
                              for label in ("holdout", "holdout_cost_stress")},
    }


if __name__ == "__main__":
    data, output = map(Path, sys.argv[1:])
    report = compare(data)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Selected on first interval:", report["picked_in_tune"])
    print("Passed later checks:", report["profiles"])
    print("Experimental tail-risk profiles:", report["paper_profiles"])
    for scenario, choice in report["picked_in_tune"].items():
        print(scenario, {segment: rows[choice] for segment, rows in report["results"][scenario].items()})
