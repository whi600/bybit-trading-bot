"""Pair level-reaction filters with the frozen EMA archive execution."""

from argparse import ArgumentParser
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
import json
from pathlib import Path

from .ema_chart_depth_check import Account, ETH_DAYS, PAIRED_DAYS, combine_days, replay_days
from .ema_chart_optimization import Config, collect
from .execution_study import trade_events
from .price_action_history import DAY, DEFAULT_INPUTS, MINUTE, utc

PHASE = {day: ("development" if day <= 19 else "validation" if day <= 23 else "holdout")
         for day in (*ETH_DAYS, *PAIRED_DAYS)}
FILTERS = ("control", "near_level_absorption", "flow_reversal", "both")
LATENESS_MS = 1000


def signed_flow(prints, side):
    total = sum(volume for _, _, volume, _ in prints)
    return side*sum(direction*volume for _, direction, volume, _ in prints)/total if total else None


def describe_tape(signal, prints):
    ready_by = signal.at-LATENESS_MS
    eligible = [row for row in prints if signal.at-5*MINUTE <= row[0] < ready_by]
    side, level = signal.side, signal.level
    near = [row for row in eligible if abs(row[3]-level) <= signal.tolerance]
    recent = [row for row in eligible if row[0] >= ready_by-30_000]
    # Last near-zone print must precede the rebound comparison.
    last_touch = near[-1][0] if near else None
    away = [row for row in recent if last_touch is not None and row[0] > last_touch]
    opposition = signed_flow(near, side)
    fresh_flow = signed_flow(away, side)
    reclaimed = (len(away) >= 20 and side*(away[-1][3]-level) > signal.tolerance/2)
    return {"near_prints": len(near), "post_touch_prints": len(away), "near_flow": opposition,
            "after_flow": fresh_flow, "reclaimed": reclaimed,
            "near_level_absorption": len(near) >= 20 and opposition <= -.20 and reclaimed,
            "flow_reversal": (len(near) >= 20 and opposition < 0 and len(away) >= 20
                              and fresh_flow >= .20 and reclaimed)}


def archive_trades(day, symbol, symbols, extra):
    if len(symbols) == 1:
        return DEFAULT_INPUTS.parent/"eth-recheck-inputs"/f"trades-{day}.csv.gz"
    folder = DEFAULT_INPUTS if day in (20, 23) else extra
    return folder/f"{symbol}-trades-{day}.csv.gz"


def tape_for_day(day, symbols, configs, signals, extra):
    stats, features = Counter(), {}
    for symbol in symbols:
        sites = sorted([s for s in signals if s.symbol == symbol], key=lambda s: s.at)
        if not sites:
            continue
        prints = [[] for _ in sites]
        times = [signal.at for signal in sites]
        for at, _, (direction, price, volume, rpi) in trade_events(archive_trades(day, symbol, symbols, extra), stats):
            if at >= times[-1]-LATENESS_MS:
                break
            stats[f"{symbol}_trade_events_read"] += 1
            if rpi:
                continue
            first = bisect_right(times, at+LATENESS_MS)
            until = bisect_right(times, at+5*MINUTE, lo=first)
            for i in range(first, until):
                prints[i].append((at, direction, volume, price))
        for signal, tape in zip(sites, prints, strict=True):
            features[symbol, signal.at] = describe_tape(signal, tape)
    admissions = {name: set() for name in configs}
    for key, context in features.items():
        admissions["control"].add(key)
        for name in FILTERS[1:-1]:
            if context[name]:
                admissions[name].add(key)
        if context["near_level_absorption"] and context["flow_reversal"]:
            admissions["both"].add(key)
    bundle = replay_days((day,), symbols, {name: Account(cfg) for name, cfg in configs.items()}, signals,
                         DEFAULT_INPUTS, extra, admissions=admissions)
    return {**bundle, "tape_stats": dict(stats),
            "features": [{"symbol": symbol, "at": at, **row} for (symbol, at), row in features.items()]}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--optimization", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prior = json.loads(args.optimization.read_text(encoding="utf-8"))
    frozen = Config(**prior["selected"])
    if (frozen.entry, frozen.target, frozen.minutes, frozen.early) != ("market", "cost", 15, False):
        parser.error("Тест ленты использует прежний профиль рыночного входа.")
    # The core or its filters share the same wick signals, exit plan and risk.
    configs = {name: replace(frozen) for name in FILTERS}
    extra = DEFAULT_INPUTS.parent/"execution-inputs"
    phases, _ = collect(DEFAULT_INPUTS, extra)
    archive_signals = phases["prior_chart_period"]+phases["recent"]
    observed = {}
    with ProcessPoolExecutor(max_workers=8) as pool:
        jobs = {}
        for day in sorted(PHASE):
            symbols = ("BTCUSDT", "ETHUSDT") if day in PAIRED_DAYS else ("ETHUSDT",)
            since = utc(f"2026-11-{day:02d}")
            current = [s for s in archive_signals if since <= s.at <= since+DAY-20*MINUTE and s.symbol in symbols]
            jobs[pool.submit(tape_for_day, day, symbols, configs, current, extra)] = day
        for future in as_completed(jobs):
            day = jobs[future]
            observed[day] = future.result()
            print(f"Ноябрь {day}: {len(observed[day]['features'])} сценариев с замером ленты.", flush=True)
    groups = {phase: combine_days({d: observed[d] for d in sorted(observed) if PHASE[d] == phase}, configs)
              for phase in ("development", "validation", "holdout")}
    credible = {mode: row for mode, row in groups["development"]["variants"].items()
                if mode != "control" and row["closed"] >= 4 and row["net_usdt"] > 0}
    choice = max(credible, key=lambda name: credible[name]["net_usdt"], default=None)
    if choice:
        check = [groups[phase]["variants"][choice] for phase in ("validation", "holdout")]
        if any(row["closed"] < 4 or row["net_usdt"] <= 0 for row in check):
            choice = None
    report = {"source": "Bybit public trades and order book archives", "latency_ms": 300,
              "phases_by_day_utc": PHASE, "confirmed_filter": choice,
              "method": ["No prints from the last second before the decision, nor any later prints.",
                         "Against-signal taker flow near the level, then reclaimed price with at least 20 prints.",
                         "Flow reversal also requires aligned signed volume after the visit.",
                         "Independent $50 paper account at start of each UTC day; fixed frozen chart and execution settings.",
                         "To qualify a filter must show >=4 closed trades and positive net on all three phases."],
              "stages": groups}
    part = args.output.with_suffix(".part")
    part.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)+"\n", encoding="utf-8")
    part.replace(args.output)


if __name__ == "__main__":
    main()
