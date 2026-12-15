"""Paper comparison of net targets, execution routes and volume limits."""

from collections import Counter
from dataclasses import asdict, dataclass
from itertools import product
import json
from math import ceil, floor
from pathlib import Path
from statistics import mean, median
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from terminal.engine import Engine, RiskSettings, SYMBOLS
from terminal.market import MarketFeed
from terminal.overnight_score import HORIZON_SECONDS, MINUTE_MS, trade_paths, utc
from terminal.strategy import PythonStrategy

MARKET_FEE = 0.00055
LIMIT_FEE = 0.00020
START_BALANCE = 50.0
LEVERAGE = 10
DAY_MS = 1440 * MINUTE_MS
LOTS = {"BTCUSDT": (0.001, 0.10), "ETHUSDT": (0.01, 0.01)}
ROUTES = ("market", "post_only_entry", "post_only_entry_and_target")
RATIOS = (0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3, 4, "three_usdt")
SCOPES = ("all", "breakout", "failed_breakout", *(
    f"{scenario}/{condition}" for scenario in ("breakout", "failed_breakout")
    for condition in ("BTCUSDT", "ETHUSDT", "LONG", "SHORT", "high_volume", "aligned_prior")
))


@dataclass(frozen=True)
class Plan:
    route: str
    risk_usdt: int
    stop_multiple: float
    max_minutes: int
    target: float | str
    scope: str


@dataclass(frozen=True)
class Entry:
    path: object
    at: int
    bar_index: int
    price: float
    stop: float
    step: float
    tick: float
    entry_fee: float
    unit_risk: float


@dataclass(frozen=True)
class Order:
    entry: Entry
    close_at: int
    quantity: float
    net: float
    reason: str
    goal: float
    risk: float


def round_price(value, tick, upward):
    return (ceil(value / tick - 1e-9) if upward else floor(value / tick + 1e-9)) * tick


def unit_net(entry, fill, side, entry_fee, exit_fee):
    return side * (fill - entry) - entry * entry_fee - fill * exit_fee


def market_exit(path, price):
    return price * (1 - path.side * path.slippage)


def prepare(path, route, stop_multiple, through_bps):
    symbol = path.base.split("/")[0]
    step, tick = LOTS[symbol]
    side = path.side
    opening = path.rows[0][1]
    maker = route != "market"
    entry = path.entry
    entry_fee = LIMIT_FEE if maker else MARKET_FEE
    index = 0
    if maker:
        resting = opening * (1 - side * path.spread_bps / 20_000)
        entry = round_price(resting, tick, upward=side < 0)
        through = max(tick, entry * through_bps / 10_000)
        for index, row in enumerate(path.rows[:2]):
            extreme = row[3] if side > 0 else row[2]
            if side * (entry - extreme) >= through:
                break
        else:
            return None
    if side * (entry - path.stop) <= 0:
        return None
    enlarged = entry + stop_multiple * (path.stop - entry)
    stop = round_price(enlarged, tick, upward=side < 0)
    risk = -unit_net(entry, market_exit(path, stop), side, entry_fee, MARKET_FEE)
    return Entry(path, path.rows[index][0], index, entry, stop, step, tick, entry_fee, risk)


def qty(entry, risk_limit, balance=START_BALANCE):
    reserve = entry.price * (1 / LEVERAGE + entry.entry_fee + 1.1 * MARKET_FEE)
    cap = min(balance / reserve, risk_limit / entry.unit_risk)
    quantity = floor(cap / entry.step + 1e-9) * entry.step
    return quantity if quantity >= entry.step and quantity * entry.price >= 5 else 0


def target_price(entry, net_target, route):
    path = entry.path
    passive = route == "post_only_entry_and_target"
    fee = LIMIT_FEE if passive else MARKET_FEE
    by_fill = (net_target + (path.side + entry.entry_fee) * entry.price) / (path.side - fee)
    by_quote = by_fill if passive else by_fill / (1 - path.side * path.slippage)
    return round_price(by_quote, entry.tick, upward=path.side > 0)


def replay(entry, target, max_minutes, route, through_bps):
    path = entry.path
    side, passive = path.side, route == "post_only_entry_and_target"
    factor = 1 - side * path.spread_bps / 20_000
    through = max(entry.tick, target * through_bps / 10_000)
    past = path.rows[entry.bar_index:entry.bar_index + max_minutes]
    for offset, row in enumerate(past):
        at, opening, high, low, *_ = row
        adverse, favor = (low, high) if side > 0 else (high, low)
        if side * (adverse * factor - entry.stop) <= 0:
            stop_fill = min(entry.stop, opening * factor) if side > 0 else max(entry.stop, opening * factor)
            net = unit_net(entry.price, market_exit(path, stop_fill), side, entry.entry_fee, MARKET_FEE)
            return at + MINUTE_MS, net, "SL"
        if entry.entry_fee == LIMIT_FEE and offset == 0:
            continue
        trigger = target + side * through if passive else target
        if side * ((favor if passive else favor * factor) - trigger) >= 0:
            fill = target if passive else market_exit(path, target)
            fee = LIMIT_FEE if passive else MARKET_FEE
            return at + MINUTE_MS, unit_net(entry.price, fill, side, entry.entry_fee, fee), "TP"
    last = past[-1]
    fill = market_exit(path, last[4] * factor)
    return last[0] + MINUTE_MS, unit_net(entry.price, fill, side, entry.entry_fee, MARKET_FEE), "TIME"


def plans():
    return [Plan(*values) for values in product(
        ROUTES, (1, 2), (1.0, 1.5), (30, 60, 120), RATIOS, SCOPES,
    )]


def in_scope(path, scope):
    if scope == "all":
        return True
    symbol, scenario, action = path.base.split("/")
    expected, _, condition = scope.partition("/")
    if expected != scenario:
        return False
    if not condition or condition in (symbol, action):
        return True
    volume, aligned, _ = path.fine.rsplit("/", 1)[1].split(":")
    return (condition == "high_volume" and volume == "1") or (condition == "aligned_prior" and aligned == "1")


def metrics(orders, eligible, attempts, missed):
    pnl = [order.net for order in orders]
    profit = [value for value in pnl if value > 0]
    loss = [-value for value in pnl if value < 0]
    total = peak = drawdown = 0
    for value in pnl:
        total += value
        peak = max(peak, total)
        drawdown = max(drawdown, peak - total)
    return {"signals": eligible, "attempted": attempts, "missed": missed, "trades": len(pnl),
            "net_usdt": round(total, 4), "mean_net_usdt": round(mean(pnl), 5) if pnl else None,
            "profitable": len(profit), "win_rate": round(len(profit) / len(pnl), 4) if pnl else None,
            "avg_win_usdt": round(mean(profit), 5) if profit else None,
            "avg_loss_usdt": round(mean(loss), 5) if loss else None,
            "median_position_usdt": round(median(order.entry.price * order.quantity for order in orders), 2) if orders else None,
            "median_risk_usdt": round(median(order.risk for order in orders), 4) if orders else None,
            "median_target_usdt": round(median(order.goal for order in orders), 4) if orders else None,
            "net_at_least_three": sum(value >= 3 - 1e-9 for value in pnl),
            "max_drawdown_usdt": round(drawdown, 4),
            "exits": dict(Counter(order.reason for order in orders))}


def run_group(paths, plan, through_bps, prepared, outcomes, *, compound=False):
    orders = []
    active_until = eligible = attempts = missed = 0
    cash = START_BALANCE
    for index, path in paths:
        eligible += 1
        if path.at < active_until:
            continue
        key = (index, plan.route, plan.stop_multiple)
        if key not in prepared:
            prepared[key] = prepare(path, plan.route, plan.stop_multiple, through_bps)
        entry = prepared[key]
        if entry is None:
            attempts += 1
            missed += 1
            active_until = path.at + 2 * MINUTE_MS
            continue
        risk_limit = plan.risk_usdt * min(1, cash / START_BALANCE) if compound else plan.risk_usdt
        amount = qty(entry, risk_limit, balance=cash)
        if amount == 0:
            continue
        attempts += 1
        unit_goal = 3.0 / amount if plan.target == "three_usdt" else plan.target * entry.unit_risk
        price = target_price(entry, unit_goal, plan.route)
        exit_key = (key, price, plan.max_minutes)
        if exit_key not in outcomes:
            outcomes[exit_key] = replay(entry, price, plan.max_minutes, plan.route, through_bps)
        active_until, net, reason = outcomes[exit_key]
        realized = net * amount
        if compound:
            cash += realized
        orders.append(Order(entry, active_until, amount, realized, reason, unit_goal * amount, entry.unit_risk * amount))
    return metrics(orders, eligible, attempts, missed)


def dataset(directory, stress):
    planner = Engine(MarketFeed(), ":memory:", risk=RiskSettings(slippage_bps=2 if stress else 1))
    strategy = PythonStrategy()
    try:
        paths = sorted((path for symbol in SYMBOLS for path in trade_paths(
            directory, symbol, strategy, planner, spread_bps=2 if stress else 1,
        )), key=lambda path: (path.at, path.base))
    finally:
        planner.close()
    return list(enumerate(paths))


def evaluate_grid(directory):
    paths = dataset(directory, False)
    first, last = paths[0][1].at, paths[-1][1].at
    middle = (first + (last - first) // 2) // DAY_MS * DAY_MS
    cutoff = (first + (last - first) * 3 // 4) // DAY_MS * DAY_MS
    horizon = HORIZON_SECONDS * 1000
    train = [item for item in paths if item[1].at + horizon < middle]
    validation = [item for item in paths if middle <= item[1].at < cutoff - horizon]
    holdout = [item for item in paths if item[1].at >= cutoff]
    base = Plan("market", 1, 1.0, 120, 3, "all")
    index, candidates, prepared, outcomes = {}, plans(), {}, {}
    def split_scope(rows):
        return {scope: [item for item in rows if in_scope(item[1], scope)] for scope in SCOPES}

    training_rows, validation_rows, holdout_rows = map(split_scope, (train, validation, holdout))
    for plan in candidates:
        index[plan] = {label: run_group(rows[plan.scope], plan, 1, prepared, outcomes)
                       for label, rows in (("train", training_rows), ("validation", validation_rows))}
    print(f"Completed {len(candidates)} combinations on the first two periods.", flush=True)
    selected = {}
    buckets = {
        "best_any": candidates,
        "target_3": [plan for plan in candidates if plan.target == "three_usdt"],
        "risk_cap_1": [plan for plan in candidates if plan.risk_usdt == 1 and plan.target != "three_usdt"],
        "risk_cap_2": [plan for plan in candidates if plan.risk_usdt == 2 and plan.target != "three_usdt"],
        "unfiltered_scenarios": [plan for plan in candidates if "/" not in plan.scope],
        **{route: [plan for plan in candidates if plan.route == route] for route in ROUTES},
    }
    for bucket, options in buckets.items():
        enough = [plan for plan in options if index[plan]["train"]["trades"] >= 45
                  and index[plan]["validation"]["trades"] >= 20]
        trained = sorted(enough, key=lambda plan: index[plan]["train"]["net_usdt"], reverse=True)[:12]
        if trained:
            choice = max(trained, key=lambda plan: index[plan]["validation"]["net_usdt"])
            selected[bucket] = choice
    outcomes.clear()
    prepared.clear()
    stress = split_scope([item for item in dataset(directory, True) if item[1].at >= cutoff])
    sp, so = {}, {}
    ordered = [base, *dict.fromkeys(plan for plan in selected.values() if plan != base)]
    results = []
    for plan in ordered:
        scope = plan.scope
        result = {"plan": asdict(plan), **index[plan],
                  "holdout": run_group(holdout_rows[scope], plan, 1, prepared, outcomes),
                  "holdout_compounded": run_group(holdout_rows[scope], plan, 1, prepared, outcomes, compound=True),
                  "holdout_cost_stress": run_group(stress[scope], plan, 3, sp, so),
                  "labels": [label for label, choice in selected.items() if choice == plan]}
        results.append(result)
        print(result["plan"], result["holdout"], flush=True)
    best = selected.get("best_any", base)
    ratio_comparison = {}
    for target in (0.5, 1, 1.5, 2, 3, "three_usdt"):
        plan = Plan(best.route, best.risk_usdt, best.stop_multiple, best.max_minutes, target, best.scope)
        ratio_comparison[str(target)] = run_group(holdout_rows[best.scope], plan, 1, prepared, outcomes)
    return {
        "source": "https://bybit-exchange.github.io/docs/v5/market/kline",
        "instrument_specs": "https://bybit-exchange.github.io/docs/v5/market/instrument",
        "balance": START_BALANCE, "leverage": LEVERAGE, "fees": {"maker": LIMIT_FEE, "taker": MARKET_FEE},
        "first_signal": utc(first), "train_until": utc(middle), "holdout_from": utc(cutoff), "last_signal": utc(last),
        "limits": {"btc_qty_step": LOTS["BTCUSDT"][0], "eth_qty_step": LOTS["ETHUSDT"][0], "minimum_notional": 5},
        "method": ["One active position, including a pending Post-Only order.",
                   "A passive entry must trade through by at least one basis point within two bars.",
                   "The stress test uses 2 bps spread, 2 bps market slippage per side and 3 bps penetration.",
                   "Passive take-profit orders only count on confirmed trade-through. Stops and timed exits use market.",
                   "If stop and target occur inside the same minute, stop takes priority.",
                   "Fixed-size tables reset the sizing budget at the start of every order. Compounded holdout uses available equity.",
                   "All position plans are compared on historical candidate signals without the previous score filter.",
                   "Filters use setup, symbol, direction, volume ≥1.5× median or already-observed trend alignment.",
                   "Finalists are selected from train and validation before running the last period."],
        "comparison_count": len(candidates), "finalists": results,
        "holdout_same_setup_different_target": ratio_comparison,
        "grid": [{"plan": asdict(plan), **values} for plan, values in index.items()],
    }


if __name__ == "__main__":
    inputs, output = map(Path, sys.argv[1:])
    result = evaluate_grid(inputs)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
