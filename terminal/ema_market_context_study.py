"""Test clock-adjusted candle activity on the frozen EMA/level setup."""

from argparse import ArgumentParser
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
import json
from pathlib import Path
from statistics import mean, median

from .ema_chart_optimization import (
    COSTS, PERIODS, SYMBOLS, Config, collect, fill_price, input_for, portfolio, settle,
)
from .price_action_history import DAY, DEFAULT_INPUTS, MINUTE

WINDOW = 28*DAY
MIN_PRIOR = 36
RAW_LOOKBACK = 20
FILTERS = ("frozen_baseline", "recent_volume", "clock_volume", "clock_quiet", "clock_range",
           "clock_volume_normal_range", "clock_volume_expanded_range",
           "two_minute_hold", "touch_and_hold", "within_zone_and_hold")
MIN_COHORT = {"development": 6, "validation": 5, "holdout": 5}
SOURCES = {
    "seasonality": "https://arxiv.org/abs/2109.12142",
    "volume": "https://doi.org/10.1111/j.1540-6261.1994.tb04424.x",
    "patterns": "https://business.columbia.edu/sites/default/files-efs/pubfiles/19268/Lo-Mamaysky_wang_foundations.pdf",
    "level_reaction": "https://www.newyorkfed.org/medialibrary/media/research/staff_reports/sr125.pdf",
}


def clock_context(bars, wanted):
    """Use only complete candles strictly before the signal candle as references."""
    groups = defaultdict(deque)
    recent = deque(maxlen=RAW_LOOKBACK)
    features = {}
    for bar in bars:
        at = bar["time"]
        close = bar["close"]
        if close <= 0 or bar["volume"] <= 0 or bar["high"] <= bar["low"]:
            continue
        turnover = bar["volume"]*close
        amplitude = (bar["high"]-bar["low"])/close
        clock = datetime.fromtimestamp(at/1000, UTC)
        previous = groups[(clock.hour, clock.weekday() >= 5)]
        while previous and previous[0][0] < at-WINDOW:
            previous.popleft()
        decision_at = at+5*MINUTE
        if decision_at in wanted and len(previous) >= MIN_PRIOR and len(recent) == RAW_LOOKBACK:
            features[decision_at] = {
                "clock_volume": turnover/median(row[1] for row in previous),
                "clock_range": amplitude/median(row[2] for row in previous),
                "recent_volume": turnover/median(recent),
                "reference_candles": len(previous),
            }
        previous.append((at, turnover, amplitude))
        recent.append(turnover)
    return features


def level_reaction(signal, minutes):
    """Distinguish a brief visual wick from a level reclaimed by two M1 closes."""
    bars = [minutes.get(at) for at in range(signal.at-5*MINUTE, signal.at, MINUTE)]
    if any(bar is None for bar in bars):
        return None
    boundary = signal.level
    side = signal.side
    extreme = "low" if side > 0 else "high"
    relative_excursion = [side*(bar[extreme]-boundary) for bar in bars]
    touches = [i for i, move in enumerate(relative_excursion) if move <= signal.tolerance/2]
    sustained = bool(touches and touches[-1] <= 3 and
                     all(side*(bar["close"]-boundary) > signal.tolerance/2 for bar in bars[-2:]))
    return {"last_touch_minute": touches[-1]+1 if touches else None,
            "closed_above_level_in_trade_direction_twice": sustained,
            "crossed_exact_level": min(relative_excursion) < 0}


def gates(metrics):
    clock_volume = metrics["clock_volume"]
    width = metrics["clock_range"]
    return {
        "frozen_baseline": True,
        "recent_volume": metrics["recent_volume"] >= 1.5,
        "clock_volume": clock_volume >= 1.5,
        "clock_quiet": clock_volume <= .75,
        "clock_range": width >= 1.5,
        "clock_volume_normal_range": clock_volume >= 1.5 and width <= 1.5,
        "clock_volume_expanded_range": clock_volume >= 1.5 and width > 1.5,
        "two_minute_hold": metrics["closed_above_level_in_trade_direction_twice"],
        "touch_and_hold": metrics["closed_above_level_in_trade_direction_twice"] and metrics["crossed_exact_level"],
        "within_zone_and_hold": metrics["closed_above_level_in_trade_direction_twice"] and not metrics["crossed_exact_level"],
    }


def play(signals, features, cfg, spread, slippage):
    half, slip = spread/20_000, slippage/10_000
    grouped = defaultdict(list)
    seen = Counter()
    context_missing = 0
    for signal in sorted(signals, key=lambda s: (s.at, s.symbol)):
        if cfg.candle not in ("all", signal.candle) or cfg.context == "hourly" and signal.timeframe != 60:
            continue
        metrics = features.get((signal.symbol, signal.at))
        if metrics is None:
            context_missing += 1
            continue
        fill, reason = fill_price(signal, cfg.entry, half, slip)
        trade, reason = (settle(signal, fill, cfg.target, cfg.minutes, cfg.early, half, slip)
                         if fill is not None else (None, reason))
        for label, allowed in gates(metrics).items():
            if allowed:
                seen[label] += 1
                grouped[label].append((signal, trade, reason))
    out = {}
    for label in FILTERS:
        result = portfolio(grouped[label], cfg, record=True)
        trades = result["trades"]
        result["chart_candidates"] = seen[label]
        result["net_per_trade_usdt"] = round(mean(t["net_usdt"] for t in trades), 8) if trades else None
        planned = sum(t["risk_usdt"] for t in trades)
        result["net_per_usdt_planned_risk"] = round(sum(t["net_usdt"] for t in trades)/planned, 8) if planned else None
        for trade in trades:
            trade.update(features[(trade["symbol"], trade["signal_at"])])
        out[label] = result
    return {"context_missing": context_missing, "filters": out}


def study(inputs, extra, cfg):
    phases, _ = collect(inputs, extra)
    features = {}
    for symbol in SYMBOLS:
        history, _ = input_for(inputs, extra, symbol)
        signals = {row.at: row for channel in phases.values() for row in channel if row.symbol == symbol}
        for at, value in clock_context(history.bars["5"], signals).items():
            reaction = level_reaction(signals[at], history.minute)
            if reaction is not None:
                features[symbol, at] = {**value, **reaction}
    stages = {stage: {cost: play(signals, features, cfg, *args) for cost, args in COSTS.items()}
              for stage, signals in phases.items()}

    def performance(stage, label):
        results = [data["filters"][label] for data in stages[stage].values()]
        return min(row["closed"] for row in results), min(row["net_usdt"] for row in results)

    dev_filters = next(iter(stages["development"].values()))["filters"]
    candidates = {label: performance("development", label) for label in dev_filters if label != "frozen_baseline"}
    adequately_sampled = {label: net for label, (n, net) in candidates.items() if n >= MIN_COHORT["development"]}
    selected = max(adequately_sampled, key=adequately_sampled.get, default=None)
    status = "no_diagnostic_with_enough_trades"
    if selected is not None:
        if adequately_sampled[selected] <= 0:
            status = "no_positive_development_candidate"
        else:
            validation_n, validation_net = performance("validation", selected)
            holdout_n, holdout_net = performance("holdout", selected)
            status = "passed_all_checks" if (validation_n >= MIN_COHORT["validation"] and validation_net > 0
                                             and holdout_n >= MIN_COHORT["holdout"] and holdout_net > 0) else "unconfirmed"
    return {"sources": SOURCES, "frozen_configuration": cfg.__dict__, "periods_utc": PERIODS,
            "minimum_trades_under_each_cost": MIN_COHORT, "selected_on_development": selected, "status": status,
            "method": {"clock": "Median prior 5m observations within 28 days, same UTC hour and weekday/weekend class. "
                                "Current candle is excluded from reference; turnover proxy is volume times close.",
                       "recent": "Median turnover of 20 previous closed 5m candles.",
                       "reaction": "Use only the five M1 bars inside the closed M5 signal. After the last visit to the zone, "
                                   "require two M1 closes away from it; track exact-level penetration separately.",
                       "comparison": "Same chart signals, sizing, entries and exits as the frozen setup. Filtered and "
                                     "unfiltered accounts share the eligibility cohort with causal volume reference.",
                       "scope": "Thresholds are our experimental translation, not trading rules from the cited studies. "
                                "Historical windows were used before for the underlying EMA strategy."},
            "stages": stages}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--optimization", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prior = json.loads(args.optimization.read_text(encoding="utf-8"))
    cfg = Config(**prior["selected"])
    report = study(DEFAULT_INPUTS, DEFAULT_INPUTS.parent/"execution-inputs", cfg)
    temp = args.output.with_suffix(".part")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    temp.replace(args.output)


if __name__ == "__main__":
    main()
