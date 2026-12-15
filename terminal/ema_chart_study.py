"""Paired historical comparison of EMA entry filters on identical paper trades."""

from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from decimal import Decimal
import json
from pathlib import Path

from .capital import Lot
from .ema_chart import apply_chart, bracket_check, chart_context, forecast_pullback, pullback_paths, visual_pullback
from .intraday import BTC, ETH, COST_POLICY, HORIZON, STEP, Book, Check, Sizing, pullback_check, pullback_samples, pullbacks
from .price_action_history import DAY, DEFAULT_INPUTS, LOT_STEPS, MINUTE, STARTING, History, read_json, utc

PERIODS = {"initial": ("2026-11-03", "2026-11-12"), "control": ("2026-11-12", "2026-11-24")}
VARIANTS = ("all_signals", "old_projection", "closed_outcomes", "chart_only", "chart_and_closed_outcomes")


def run_symbol(inputs, key, spread_bps):
    symbol = key[1]
    history = History(read_json(inputs / f"{symbol}-linear-1.json.gz"))
    candles = [(bar["time"], *(bar[k] for k in ("open", "high", "low", "close", "volume")))
               for bar in history.bars["5"]]
    setups = pullbacks(candles)
    times = [bar[0] for bar in candles]
    setup_times = [setup.at for setup in setups]
    funding = sorted(row[0] for row in read_json(inputs / f"{symbol}-funding.json.gz"))
    lot = Lot(LOT_STEPS[symbol], LOT_STEPS[symbol], Decimal("5"))
    sizing = Sizing(STARTING.balance, STARTING.leverage, {key: lot})
    results = defaultdict(list)
    visual_only = defaultdict(list)
    visual_rejections = defaultdict(Counter)
    skipped = Counter()

    def prepare(setup):
        at = setup.at
        minutes = [history.minute.get(when) for when in range(at, at+HORIZON, MINUTE)]
        if any(row is None for row in minutes):
            return Check("data_gap"), None, None, None, ()
        funding_index = bisect_right(funding, at)
        if at in funding or funding_index == len(funding):
            return Check("funding_window"), None, None, None, ()
        mid = minutes[0]["open"]
        half = spread_bps/20_000
        books = {key: Book(at, ((mid*(1-half), 100.),), ((mid*(1+half), 100.),))}
        rate = {key: funding[funding_index]}
        candidate, bracket = bracket_check(key, setup, books, rate, at, sizing)
        path = [tuple(row[k] for k in ("open", "high", "low", "close")) for row in minutes]
        return candidate, bracket, books, rate, path

    def result(setup, candidate, bracket, path, **details):
        leg, = candidate.entry.legs
        reason, price, minute = bracket.settle(path)
        return {"at": setup.at, "symbol": symbol, "side": setup.side, "net_usdt": leg.pnl(price),
                "closed_at": setup.at+(minute+1)*MINUTE, "exit": reason, **details}

    for stage, (since, until) in PERIODS.items():
        start, end = utc(since), utc(until)-HORIZON
        left_setup = bisect_left(setup_times, start)
        right_setup = bisect_right(setup_times, end)
        for setup in setups[left_setup:right_setup]:
            at = setup.at
            candidate, bracket, books, rate, path = prepare(setup)
            if candidate.entry is None:
                skipped[stage, candidate.reason] += 1
                continue
            cutoff = bisect_left(times, at)
            end_known_setups = bisect_right(setup_times, at-HORIZON)
            left = bisect_left(times, at-30*DAY)
            first_setup = bisect_left(setup_times, at-30*DAY+150*STEP)
            known = candles[left:cutoff]
            earlier = setups[first_setup:end_known_setups]
            old = pullback_check(key, setup, pullback_samples(known, earlier)[setup.side], books, rate, at, sizing,
                                 policy=COST_POLICY)
            repaired = forecast_pullback(candidate, bracket, setup, pullback_paths(known, earlier)[setup.side])
            visual = apply_chart(candidate, bracket, chart_context(known[-750:], setup))
            allowed = {"all_signals": True, "old_projection": old.entry is not None,
                       "closed_outcomes": repaired.entry is not None, "chart_only": visual.entry is not None,
                       "chart_and_closed_outcomes": repaired.entry is not None and visual.entry is not None}
            results[stage].append(result(setup, candidate, bracket, path, selected=allowed,
                                         old_projection_usdt=old.projected, calibrated_expected_usdt=repaired.projected,
                                         old_reason=old.reason, calibrated_reason=repaired.reason, chart_reason=visual.reason,
                                         chart_evidence=visual.entry.analysis if visual.entry else None))
        for at in range(start, end+STEP, STEP):
            right = bisect_left(times, at)
            setup, context = visual_pullback(candles[max(0, right-750):right], at)
            if setup is None:
                visual_rejections[stage][context[0]] += 1
                continue
            candidate, bracket, _, _, path = prepare(setup)
            visual = apply_chart(candidate, bracket, context)
            if visual.entry:
                visual_only[stage].append(result(setup, visual, bracket, path, selected={"standalone": True},
                                                 chart_evidence=visual.entry.analysis))
            else:
                visual_rejections[stage][visual.reason] += 1
    return results, skipped, visual_only, visual_rejections


def summarize(rows, variant):
    selected = [row for row in rows if row["selected"][variant]]
    net = sum(row["net_usdt"] for row in selected)
    return {"signals": len(rows), "selected": len(selected), "wins": sum(row["net_usdt"] > 0 for row in selected),
            "net_usdt": round(net, 6), "per_original_signal_usdt": round(net/len(rows), 6) if rows else None,
            "exit_reasons": dict(Counter(row["exit"] for row in selected))}


def run(inputs):
    comparisons = {}
    for spread in (1., 2.):
        btc, btc_skips, btc_visual, btc_visual_rejections = run_symbol(inputs, BTC, spread)
        eth, eth_skips, eth_visual, eth_visual_rejections = run_symbol(inputs, ETH, spread)
        skips = btc_skips + eth_skips
        stages = {}
        for stage in PERIODS:
            rows = sorted(btc[stage] + eth[stage], key=lambda row: (row["at"], row["symbol"]))
            chart = sorted(btc_visual[stage] + eth_visual[stage], key=lambda row: (row["at"], row["symbol"]))
            stages[stage] = {"independent_signals": {variant: summarize(rows, variant) for variant in VARIANTS},
                             "by_symbol": {symbol: {variant: summarize([row for row in rows if row["symbol"] == symbol], variant)
                                                    for variant in VARIANTS} for symbol in (BTC[1], ETH[1])},
                             "skipped": {reason: count for (phase, reason), count in skips.items() if phase == stage},
                             "signals": rows,
                             "candles_without_ema": {"outcomes": summarize(chart, "standalone"),
                                                     "rejections": dict(btc_visual_rejections[stage]+eth_visual_rejections[stage]),
                                                     "signals": chart}}
        comparisons[str(spread)] = stages
    return {"periods_utc": PERIODS, "balance_usdt_per_signal": float(STARTING.balance), "leverage": STARTING.leverage,
            "notes": [
                "All filters face identical signal, entry, initial stop, target (net two times estimated costs), and 15m limit.",
                "Historical signal labels use only previously completed 5m paths. No tuning on either measurement window.",
                "Trades use M1 opening, 1 or 2 bps synthetic spread, 1bp per-side slippage and 5.5bp per-side fees.",
                "The stop is chosen first if both levels appear inside the same minute. Funding-crossing entries are excluded.",
                "Independent fixed-size paper attempts can overlap. The totals do not represent one portfolio.",
            ], "spread_bps": comparisons}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".part")
    temporary.write_text(json.dumps(run(args.inputs), ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    temporary.replace(args.output)


if __name__ == "__main__":
    main()
