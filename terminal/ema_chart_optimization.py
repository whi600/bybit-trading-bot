"""Chronological, portfolio-aware paper comparison of EMA and candle entries."""

from argparse import ArgumentParser
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from heapq import heappop, heappush
from itertools import product
import json
from pathlib import Path

from .capital import order_capital
from .ema_chart import chart_context
from .intraday import LINEAR_FEE, SLIPPAGE, STEP, pullbacks
from .price_action_history import DAY, DEFAULT_INPUTS, LOT_STEPS, MINUTE, History, read_json, utc

SYMBOLS = ("BTCUSDT", "ETHUSDT")
PERIODS = {
    "development": ("2026-07-03", "2026-08-15"),
    "validation": ("2026-08-15", "2026-09-22"),
    "holdout": ("2026-09-22", "2026-11-03"),
    "prior_chart_period": ("2026-11-03", "2026-11-24"),
    "recent": ("2026-11-24", "2026-11-27"),
}
ENTRIES = ("market", "half_limit", "level_limit", "confirmed_retest")
TARGETS = ("cost", 1., 1.5, 2., 3.)
HOLDS = (15, 30, 60)
WAIT = 8
CANDLES = ("all", "rejection_wick", "engulfing_body")
RISK_PROFILES = ((None, "shared"), (.5, "single"), (.5, "direction_cap"), (.5, "shared"),
                 (1., "single"), (1., "direction_cap"), (1., "shared"))
CONTEXTS = ("all", "hourly")
COSTS = {"ordinary": (1., 1.), "stress": (2., 2.)}
BUDGET = 50.
LEVERAGE = 10
MIN_NOTIONAL = 5.
MAKER_FEE = .0002
DEVELOPMENT_MIN = 12
VALIDATION_MIN = 6


@dataclass(frozen=True)
class Signal:
    symbol: str
    at: int
    side: int
    stop: float
    level: float
    tolerance: float
    nearest: float | None
    timeframe: int
    candle: str
    next_funding: int
    path: tuple


@dataclass(frozen=True)
class Trade:
    symbol: str
    signal_at: int
    side: int
    filled_at: int
    closed_at: int
    entry: float
    target_quote: float
    stop_quote: float
    risk_unit: float
    goal_unit: float
    pnl_unit: float
    margin_unit: float
    closing_reason: str


@dataclass(frozen=True)
class Config:
    entry: str
    target: float | str
    minutes: int
    early: bool
    candle: str
    context: str
    cap: float | None
    portfolio: str


def input_for(inputs, extra, symbol):
    candle_paths = (inputs / f"pairs41-jul-sep-{symbol}-linear-1.json.gz", inputs / f"{symbol}-linear-1.json.gz",
                    extra / f"{symbol}-linear-1-extra.json.gz", extra / f"{symbol}-linear-1-ema-26.json.gz")
    rate_paths = (inputs / f"pairs41-{symbol}-funding.json.gz", extra / f"{symbol}-funding-extra.json.gz",
                  extra / f"{symbol}-funding-ema-26.json.gz")
    candles = [row for path in candle_paths for row in read_json(path)]
    if any(b[0]-a[0] != MINUTE for a, b in zip(candles, candles[1:])):
        raise ValueError(f"Неполное покрытие минутных свечей {symbol}")
    funding = sorted({row[0] for path in rate_paths for row in read_json(path)})
    return History(candles), funding


def collect(inputs, extra):
    phases = {phase: [] for phase in PERIODS}
    rejected = {phase: Counter() for phase in PERIODS}
    boundaries = [(phase, utc(left), utc(right)) for phase, (left, right) in PERIODS.items()]
    for symbol in SYMBOLS:
        history, funding = input_for(inputs, extra, symbol)
        bars = [(row["time"], *(row[k] for k in ("open", "high", "low", "close", "volume")))
                for row in history.bars["5"]]
        index = {row[0]+STEP: i+1 for i, row in enumerate(bars)}
        for setup in pullbacks(bars):
            at = setup.at
            stage = next((key for key, begin, end in boundaries if begin <= at <= end-(WAIT+max(HOLDS))*MINUTE), None)
            if stage is None:
                continue
            finish = index[at]
            reason, evidence = chart_context(bars[max(0, finish-750):finish], setup)
            rejected[stage][reason] += 1
            if evidence is None:
                continue
            future = [history.minute[t] for t in range(at, at+(WAIT+max(HOLDS))*MINUTE, MINUTE)]
            path = tuple(tuple(bar[k] for k in ("open", "high", "low", "close")) for bar in future)
            index_funding = bisect_right(funding, at)
            if at in funding or index_funding == len(funding):
                rejected[stage]["funding_at_signal_or_missing"] += 1
                continue
            phases[stage].append(Signal(symbol, at, setup.side, setup.invalidation, evidence["level"],
                                       .35*setup.typical_range*setup.close, evidence["next_opposing_level"],
                                       evidence["level_timeframe_minutes"], evidence["candle"], funding[index_funding], path))
    return phases, rejected


def unit_pnl(side, entry, exit_price):
    return side*(exit_price-entry) - LINEAR_FEE*(entry+exit_price)


def fill_price(signal, route, half_spread, slip):
    side = signal.side
    enter_factor, exit_factor = 1+side*half_spread, 1-side*half_spread
    first_mid = signal.path[0][0]
    first_quote = first_mid * enter_factor
    if side*(first_mid*exit_factor-signal.stop) <= 0:
        return None, "invalid_at_signal"
    market = first_quote * (1+side*slip)
    if route == "market":
        return (0, market, False), "filled"
    if side*(first_quote-signal.level) <= 0:
        return None, "already_at_level"
    limit = (first_quote+signal.level)/2 if route == "half_limit" else signal.level
    ready = False
    for minute, (opening, high, low, close) in enumerate(signal.path[:WAIT]):
        adverse = low if side > 0 else high
        if route == "confirmed_retest":
            if side*(opening*exit_factor-signal.stop) <= 0:
                return None, "stop_before_entry"
            if ready:
                executable = opening*enter_factor*(1+side*slip)
                if side*(market-executable) <= 0:
                    return None, "retest_no_price_improvement"
                return (minute, executable, False), "filled"
            if side*(adverse*exit_factor-signal.stop) <= 0:
                return None, "stop_before_entry"
            ready = abs(adverse-signal.level) <= signal.tolerance and side*(close-signal.level) >= signal.tolerance/2
        else:
            # A mere touch receives no fill. Trade-through allowance proxies an unknown queue.
            if side*(adverse*enter_factor-limit) < -limit*.0001:
                return (minute, limit, True), "filled"
            if side*(adverse*exit_factor-signal.stop) <= 0:
                return None, "stop_before_entry"
    return None, "not_filled"


def settle(signal, fill, target, minutes, early, half_spread, slip):
    offset, entry, passive = fill
    if signal.at+(offset+minutes)*MINUTE >= signal.next_funding:
        return None, "funding_window"
    side, stop = signal.side, signal.stop
    executable_factor = 1-side*half_spread
    close_factor = 1-side*slip
    risk = -unit_pnl(side, entry, stop*close_factor)
    if risk <= 0:
        return None, "invalid_risk"
    if target == "cost":
        mid = signal.path[0][0]
        original_entry = mid*(1+side*half_spread)*(1+side*slip)
        original_exit = mid*executable_factor*close_factor
        original_goal = -2*unit_pnl(side, original_entry, original_exit)
        target_exit = ((side+LINEAR_FEE)*original_entry + original_goal)/(side-LINEAR_FEE)
    else:
        target_exit = ((side+LINEAR_FEE)*entry + target*risk)/(side-LINEAR_FEE)
    target_quote = target_exit/close_factor
    goal = unit_pnl(side, entry, target_exit)
    if goal <= 0:
        return None, "target_before_entry"
    if signal.nearest is not None and side*(signal.nearest-target_quote/executable_factor) <= 0:
        return None, "target_behind_level"
    zone_failed = False
    for step, (opening, high, low, close) in enumerate(signal.path[offset:offset+minutes]):
        opened = opening*executable_factor
        favorable = (high if side > 0 else low)*executable_factor
        adverse = (low if side > 0 else high)*executable_factor
        first_passive = step == 0 and passive
        # Opens are chronologically known. Within a candle a simultaneous touch is a stop.
        if side*(opened-stop) <= 0:
            reason, exit_price = "stop", opened*close_factor
        elif zone_failed:
            reason, exit_price = "level_failed", opened*close_factor
        elif not first_passive and side*(opened-target_quote) >= 0:
            reason, exit_price = "target", target_exit
        elif side*(adverse-stop) <= 0:
            reason, exit_price = "stop", stop*close_factor
        elif not first_passive and side*(favorable-target_quote) >= 0:
            reason, exit_price = "target", target_exit
        elif step == minutes-1:
            reason, exit_price = "time", close*executable_factor*close_factor
        else:
            zone_failed = early and side*(close-signal.level) < -signal.tolerance
            continue
        filled_at = signal.at+offset*MINUTE
        close_time = filled_at+(step+1)*MINUTE
        reserve = float(order_capital(Decimal(str(entry)), LEVERAGE, Decimal(str(LINEAR_FEE)), side))
        return Trade(signal.symbol, signal.at, side, filled_at, close_time, entry, target_quote, stop,
                     risk, goal, unit_pnl(side, entry, exit_price), reserve, reason), "filled"
    raise AssertionError("Позиция осталась открытой за пределами маршрута")


def precompute(signals, spread, slippage):
    half, slip = spread/20_000, slippage/10_000
    routes = {}
    for route in ENTRIES:
        fills = [(signal, *fill_price(signal, route, half, slip)) for signal in signals]
        for target, minutes, early in product(TARGETS, HOLDS, (False, True)):
            settled = []
            for signal, filling, reason in fills:
                trade, result = (settle(signal, filling, target, minutes, early, half, slip) if filling is not None
                                 else (None, reason))
                settled.append((signal, trade, result))
            routes[route, target, minutes, early] = sorted(
                settled, key=lambda row: (row[1].filled_at if row[1] else row[0].at, row[0].symbol))
    return routes


def portfolio(rows, cfg, *, record=False):
    realized = peak = drawdown = 0.
    reserved = 0.
    by_side = Counter()
    active = []
    reasons = Counter()
    dates = Counter()
    symbol_results = Counter()
    closed = wins = 0
    realized_risk = gains = losses = 0.
    worst = 0.
    executed = []
    for signal, trade, reason in [*rows, (None, None, "end")]:
        if signal is not None and ((cfg.candle != "all" and signal.candle != cfg.candle) or
                                   (cfg.context == "hourly" and signal.timeframe != 60)):
            continue
        if signal is not None and trade is None:
            reasons[reason] += 1
            continue
        while active and (trade is None or active[0][0] <= trade.filled_at):
            _, _, old, qty = heappop(active)
            net = qty*old.pnl_unit
            realized += net
            realized_risk += qty*old.risk_unit
            worst = min(worst, net)
            peak = max(peak, realized)
            drawdown = max(drawdown, peak-realized)
            reserved -= qty*old.margin_unit
            by_side[old.side] -= qty*old.risk_unit
            wins += net > 0
            gains += max(net, 0.)
            losses -= min(net, 0.)
            closed += 1
            dates[old.closed_at//DAY] += net
            symbol_results[old.symbol] += net
            reasons[old.closing_reason] += 1
            if record:
                executed.append({**asdict(old), "quantity": qty, "net_usdt": net, "risk_usdt": qty*old.risk_unit})
        if trade is None:
            break
        if any(pos.symbol == trade.symbol for _, _, pos, _ in active) or active and cfg.portfolio == "single":
            reasons["active_position"] += 1
            continue
        available = min(BUDGET, BUDGET+realized)-reserved
        if cfg.cap is not None:
            risk_room = cfg.cap - by_side[trade.side] if cfg.portfolio == "direction_cap" else cfg.cap
        else:
            risk_room = float("inf")
        step = float(LOT_STEPS[trade.symbol])
        quantity = int(max(0., min(available/trade.margin_unit, risk_room/trade.risk_unit))/step)*step
        if quantity*trade.entry < MIN_NOTIONAL or quantity <= 0:
            reasons["minimum_quantity_or_risk_budget"] += 1
            continue
        reserved += quantity*trade.margin_unit
        by_side[trade.side] += quantity*trade.risk_unit
        heappush(active, (trade.closed_at, trade.signal_at*2+SYMBOLS.index(trade.symbol), trade, quantity))
    return {"closed": closed, "wins": wins, "net_usdt": round(realized, 8), "max_closed_drawdown_usdt": round(drawdown, 8),
            "gains_usdt": round(gains, 8), "losses_usdt": round(losses, 8), "worst_trade_usdt": round(worst, 8),
            "mean_planned_risk_usdt": round(realized_risk/closed, 8) if closed else None, "positive_days": sum(x>0 for x in dates.values()),
            "trading_days": len(dates), "pnl_by_symbol": dict(symbol_results), "reasons": dict(reasons),
            **({"trades": executed} if record else {})}


def min_net(result):
    return min(metrics["net_usdt"] for metrics in result.values())


def min_count(result):
    return min(metrics["closed"] for metrics in result.values())


def run(inputs, extra):
    phases, rejected = collect(inputs, extra)
    configurations = [Config(route, target, minutes, early, candle, context, cap, lane)
                      for route, target, minutes, early, candle, context, (cap, lane)
                      in product(ENTRIES, TARGETS, HOLDS, (False, True), CANDLES, CONTEXTS, RISK_PROFILES)]
    baseline = Config("market", "cost", 15, False, "all", "all", None, "shared")

    def evaluate(stage, configs, record=False):
        output = {cfg: {} for cfg in configs}
        for cost, (spread, slip) in COSTS.items():
            cache = precompute(phases[stage], spread, slip)
            for cfg in configs:
                output[cfg][cost] = portfolio(cache[cfg.entry, cfg.target, cfg.minutes, cfg.early], cfg, record=record)
        return output

    development = evaluate("development", configurations)
    eligible = [cfg for cfg in configurations if min_count(development[cfg]) >= DEVELOPMENT_MIN]
    if not eligible:
        raise ValueError("Недостаточно сделок для отбора")
    ordered = sorted(eligible, key=lambda cfg: min_net(development[cfg]), reverse=True)
    shortlist = ordered[:12]
    # Select representatives on development only, before any later results are computed.
    representatives = {"best_per_entry": {route: next((cfg for cfg in ordered if cfg.entry == route), None) for route in ENTRIES},
                       "best_per_candle": {candle: next((cfg for cfg in ordered if cfg.candle == candle), None) for candle in CANDLES},
                       "best_per_horizon": {str(hold): next((cfg for cfg in ordered if cfg.minutes == hold), None) for hold in HOLDS}}
    picks = list(dict.fromkeys([baseline, *shortlist, *(cfg for group in representatives.values() for cfg in group.values() if cfg)]))
    validation = evaluate("validation", picks, record=True)
    approved = [cfg for cfg in shortlist if min_count(validation[cfg]) >= VALIDATION_MIN
                and min_net(validation[cfg]) > 0 and min_net(development[cfg]) > 0]
    selected = max(approved, key=lambda cfg: min_net(validation[cfg])) if approved else shortlist[0]
    # One-at-a-time diagnostics use the frozen selected setup. This keeps lower-volume
    # categories visible even when they could not meet the selection sample threshold.
    dimensions = {"entry": ENTRIES, "target": TARGETS, "minutes": HOLDS, "early": (False, True),
                  "candle": CANDLES, "context": CONTEXTS, "cap": (.5, 1.),
                  "portfolio": ("single", "direction_cap", "shared")}
    diagnostics = {dimension: [(value, replace(selected, **{dimension: value})) for value in values]
                   for dimension, values in dimensions.items()}
    diagnostic_configs = list(dict.fromkeys(cfg for variants in diagnostics.values() for _, cfg in variants))
    diagnostic_holdout = evaluate("holdout", diagnostic_configs)
    limit_configs = [replace(selected, entry=route) for route in ("half_limit", "level_limit")]
    fee_sensitivity = {}
    for name in ("development", "validation", "holdout", "recent"):
        outcomes = evaluate(name, limit_configs, record=True)
        fee_sensitivity[name] = {}
        for cfg, markets in outcomes.items():
            fee_sensitivity[name][cfg.entry] = {}
            for cost, data in markets.items():
                rebate = sum((LINEAR_FEE-MAKER_FEE)*trade["entry"]*trade["quantity"] for trade in data["trades"])
                fee_sensitivity[name][cfg.entry][cost] = {
                    "closed": data["closed"], "original": data["net_usdt"],
                    "maker_entry_with_same_fills_usdt": round(data["net_usdt"]+rebate, 8)}
    reports = {name: evaluate(name, picks, record=True) for name in ("holdout", "prior_chart_period", "recent")}
    return {"periods_utc_end_excluded": PERIODS, "budget_usdt": BUDGET, "leverage": LEVERAGE,
            "costs_spread_and_each_market_slippage_bps": COSTS, "fee_each_side": LINEAR_FEE,
            "notes": ["BTC and ETH are modeled together under each portfolio rule.",
                      "Selected on July/August development; minimum 12 trades at each cost. Top 12 form the frozen shortlist.",
                      "Promotion requires positive development and validation under both costs and >=6 validation trades per cost.",
                      "September/October is an independent EMA chart check. Earlier November results are only a diagnostic.",
                      "Limit entry requires trade-through beyond the modeled limit by 1bp; maker discounts are excluded.",
                      "In the candle model, margin is charged at execution. A waiting entry has no separate reservation.",
                      "Start with 50 USDT, use up to 50 USDT for sizing after realized losses/profits, reserve open margin.",
                      "A joint directional risk limit is on estimated stop loss. Realized gap losses can exceed it.",
                      "Same-minute ambiguous TP and stop is a stop. An intraminute passive entry has no credited TP that minute."],
            "counts": {phase: {"chart_signals": len(rows), "screening": dict(rejected[phase])} for phase, rows in phases.items()},
            "number_of_configurations": len(configurations), "eligible_development": len(eligible),
            "approved_validation": len(approved), "selected": asdict(selected), "baseline": asdict(baseline),
            "representatives": {group: {key: asdict(cfg) if cfg else None for key, cfg in by_key.items()}
                                for group, by_key in representatives.items()},
            "frozen_one_factor_changes": {
                dimension: [{"value": value, "development": development[cfg], "holdout": diagnostic_holdout[cfg]}
                            for value, cfg in variants] for dimension, variants in diagnostics.items()},
            "maker_price_sensitivity": {"half_and_level_limit": fee_sensitivity, "maker_entry_fee": MAKER_FEE,
                                        "method": "Reprice only the entry fee of the same fills. Positions, targets, sizes and exits stay fixed."},
            "finalists": [{"config": asdict(cfg), "dev_rank": shortlist.index(cfg)+1 if cfg in shortlist else None,
                           "development": development[cfg], "validation": validation[cfg],
                           **{name: report[cfg] for name, report in reports.items()}} for cfg in picks],
            "development_grid": [{"config": asdict(cfg), "development": values} for cfg, values in development.items()]}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--extra", type=Path, default=DEFAULT_INPUTS.parent/"execution-inputs")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.inputs, args.extra)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    part = args.output.with_suffix(".part")
    part.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)+"\n", encoding="utf-8")
    part.replace(args.output)


if __name__ == "__main__":
    main()
