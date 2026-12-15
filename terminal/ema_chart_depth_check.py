"""Validate the frozen market-entry EMA candidates with archived Bybit depth."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from heapq import heappop, heappush, merge
from itertools import count
import json
from pathlib import Path

from .ema_chart_optimization import BUDGET, LEVERAGE, Config, collect, unit_pnl
from .execution_study import Book, book_events
from .intraday import LINEAR_FEE, SLIPPAGE
from .price_action_history import DAY, DEFAULT_INPUTS, LOT_STEPS, MINUTE, utc

LATENCY = 300
MAX_ORDER_WAIT = 3000
PAIRED_DAYS = (20, 23, 24, 25)
ETH_DAYS = (13, 14, 15, 16, 17, 18, 19, 21, 22)


@dataclass
class Position:
    symbol: str
    side: int
    opened: int
    entry: float
    quantity: float
    stop: float
    target: float
    reserve: float
    planned_risk: float
    pending: bool = False


@dataclass
class Account:
    config: Config
    net: float = 0.
    active: dict = field(default_factory=dict)
    reasons: Counter = field(default_factory=Counter)
    trades: list = field(default_factory=list)


def enter(account, signal, book, at):
    cfg = account.config
    side = signal.side
    if signal.symbol in account.active or (cfg.portfolio == "single" and account.active):
        return None, "active_position"
    if at + cfg.minutes*MINUTE + LATENCY >= signal.next_funding:
        return None, "funding_window"
    if not book.fresh(at):
        return None, "missing_entry_book"
    if side*((book.bid if side > 0 else book.ask)-signal.stop) <= 0:
        return None, "invalid_at_fill"
    reference = (book.ask if side > 0 else book.bid)*(1+side*SLIPPAGE)
    stop_fill = signal.stop*(1-side*SLIPPAGE)
    reserved = sum(pos.reserve for pos in account.active.values())
    available = min(BUDGET, BUDGET+account.net)-reserved
    margin_factor = 1/LEVERAGE + LINEAR_FEE*(2-side/LEVERAGE)
    risk_room = cfg.cap if cfg.cap is not None else float("inf")
    if cfg.portfolio == "direction_cap":
        risk_room -= sum(pos.planned_risk for pos in account.active.values() if pos.side == side)
    step = float(LOT_STEPS[signal.symbol])
    entry = reference
    for _ in range(4):
        unit_risk = -unit_pnl(side, entry, stop_fill)
        quantity = int(max(0., min(available/(entry*margin_factor), risk_room/unit_risk))/step)*step
        if quantity <= 0 or quantity*entry < 5.:
            return None, "minimum_quantity_or_risk_budget"
        fill = book.sweep(side, quantity)
        if fill is None:
            return None, "insufficient_entry_depth"
        entry = fill*(1+side*SLIPPAGE)
        planned = -unit_pnl(side, entry, stop_fill)*quantity
        margin = quantity*entry*margin_factor
        if margin <= available and planned <= risk_room:
            break
    else:
        return None, "size_changed_at_fill"
    immediate = book.sweep(-side, quantity)
    if immediate is None:
        return None, "insufficient_exit_depth"
    goal_unit = -2*unit_pnl(side, entry, immediate*(1-side*SLIPPAGE))
    target_fill = ((side+LINEAR_FEE)*entry+goal_unit)/(side-LINEAR_FEE)
    target = target_fill/(1-side*SLIPPAGE)
    mid = (book.bid+book.ask)/2
    raw_exit = book.bid if side > 0 else book.ask
    if signal.nearest is not None and side*(signal.nearest-target*mid/raw_exit) <= 0:
        return None, "target_behind_level"
    return Position(signal.symbol, side, at, entry, quantity, signal.stop, target, margin, planned), "entered"


def files(inputs, extra, day, symbols):
    if len(symbols) == 1:
        return {symbols[0]: inputs.parent/"eth-recheck-inputs"/f"book-{day}.zip"}
    folder = inputs if day in (20, 23) else extra
    return {symbol: folder/f"{symbol}-book-{day}.zip" for symbol in symbols}


def archive_stream(path, symbol, diagnostics):
    for at, _, message in book_events(path, diagnostics):
        yield at, symbol, message


def replay_days(days, symbols, accounts, signals, inputs, extra, *, admissions=None):
    coverage = {}
    for day in days:
        start = utc(f"2026-11-{day:02d}")
        end = start + DAY
        diagnostics = Counter()
        books = {symbol: Book() for symbol in symbols}
        serial = count()
        pending = []

        def enqueue(at, kind, lane, item, detail=None):
            heappush(pending, (at, next(serial), kind, lane, item, detail))

        def advance(before):
            while pending and pending[0][0] < before:
                at, _, kind, lane, item, detail = heappop(pending)
                account = accounts[lane]
                book = books[item.symbol]
                if kind == "enter":
                    position, reason = enter(account, item, book, at)
                    account.reasons[reason] += 1
                    if position:
                        account.active[item.symbol] = position
                        enqueue(at + account.config.minutes*MINUTE, "time", lane, position)
                elif account.active.get(item.symbol) is item:
                    if kind == "time":
                        if not item.pending:
                            item.pending = True
                            enqueue(at+LATENCY, "close", lane, item, (at, "time"))
                    else:
                        trigger_at, reason = detail
                        fixed = book.sweep(-item.side, item.quantity) if book.fresh(at) else None
                        if fixed is None and at-trigger_at < MAX_ORDER_WAIT:
                            enqueue(at+100, "close", lane, item, detail)
                            continue
                        account.active.pop(item.symbol)
                        if fixed is None:
                            account.reasons["unpriced_exit"] += 1
                            continue
                        exit_price = fixed*(1-item.side*SLIPPAGE)
                        net = item.quantity*unit_pnl(item.side, item.entry, exit_price)
                        account.net += net
                        account.reasons[reason] += 1
                        trade = {**asdict(item), "closed": at, "exit_price": exit_price, "reason": reason, "net_usdt": net}
                        account.trades.append(trade)

        accepted = [s for s in signals if start <= s.at <= end-20*MINUTE and s.symbol in symbols]
        for signal in sorted(accepted, key=lambda s: (s.at, s.symbol)):
            for lane, account in accounts.items():
                if account.config.candle not in ("all", signal.candle):
                    continue
                if account.config.context == "hourly" and signal.timeframe != 60:
                    continue
                if admissions is not None and (signal.symbol, signal.at) not in admissions[lane]:
                    account.reasons["filtered_by_tape"] += 1
                    continue
                enqueue(signal.at+LATENCY, "enter", lane, signal)
        if accepted:
            replay_until = max(signal.at for signal in accepted) + 20*MINUTE
            streams = [archive_stream(path, symbol, diagnostics)
                       for symbol, path in files(inputs, extra, day, symbols).items()]
            for at, symbol, row in merge(*streams, key=lambda item: item[0]):
                if at < start:
                    continue
                if at >= replay_until:
                    break
                advance(at)
                changed, _ = books[symbol].apply(at, row)
                diagnostics[f"{symbol}_book_updates"] += 1
                if not changed or not books[symbol].fresh(at):
                    continue
                for lane, account in accounts.items():
                    position = account.active.get(symbol)
                    if position is None or position.pending:
                        continue
                    quote = books[symbol].bid if position.side > 0 else books[symbol].ask
                    reason = ("stop" if position.side*(quote-position.stop) <= 0 else
                              "target" if position.side*(quote-position.target) >= 0 else None)
                    if reason:
                        position.pending = True
                        enqueue(at+LATENCY, "close", lane, position, (at, reason))
            advance(replay_until)
            if pending or any(account.active for account in accounts.values()):
                raise ValueError(f"Прогон вышел за границы архива за {day} ноября")
        coverage[str(day)] = {"chart_signals": len(accepted), **diagnostics}
    return {"days_utc": coverage,
            "variants": {lane: {"config": asdict(account.config), "net_usdt": account.net, "closed": len(account.trades),
                                "wins": sum(t["net_usdt"] > 0 for t in account.trades),
                                "reasons": dict(account.reasons), "trades": account.trades}
                         for lane, account in accounts.items()}}


def one_day(day, symbols, configs, signals, extra):
    return replay_days((day,), symbols, {name: Account(cfg) for name, cfg in configs.items()},
                       signals, DEFAULT_INPUTS, extra)


def combine_days(days, configs):
    results = {}
    for name, cfg in configs.items():
        daily = [row["variants"][name] for row in days.values()]
        reasons = Counter()
        for row in daily:
            reasons.update(row["reasons"])
        trades = [trade for row in daily for trade in row["trades"]]
        results[name] = {"config": asdict(cfg), "net_usdt": sum(t["net_usdt"] for t in trades),
                         "closed": len(trades), "wins": sum(t["net_usdt"] > 0 for t in trades),
                         "reasons": dict(reasons), "trades": trades}
    return {"days": days, "variants": results}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--optimization", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    grid = json.loads(args.optimization.read_text(encoding="utf-8"))
    configs = {name: Config(**grid[name]) for name in ("selected", "baseline")}
    if any(cfg.entry != "market" or cfg.target != "cost" or cfg.early or cfg.minutes != 15 for cfg in configs.values()):
        parser.error("Проверка стакана поддерживает рыночный вход, обычную цель и 15 минут.")
    extra = DEFAULT_INPUTS.parent/"execution-inputs"
    phases, _ = collect(DEFAULT_INPUTS, extra)
    signals = phases["prior_chart_period"] + phases["recent"]
    jobs = {"paired_btc_eth": (PAIRED_DAYS, ("BTCUSDT", "ETHUSDT")), "eth_additional": (ETH_DAYS, ("ETHUSDT",))}
    groups = {name: {} for name in jobs}
    with ProcessPoolExecutor(max_workers=8) as pool:
        results = {}
        for group, (days, symbols) in jobs.items():
            for day in days:
                since = utc(f"2026-11-{day:02d}")
                today = [signal for signal in signals if since <= signal.at < since+DAY and signal.symbol in symbols]
                result = pool.submit(one_day, day, symbols, configs, today, extra)
                results[result] = (group, day)
        for result in as_completed(results):
            group, day = results[result]
            groups[group][day] = result.result()
            closes = {name: row["closed"] for name, row in groups[group][day]["variants"].items()}
            print(f"Ноябрь {day:02d}, {', '.join(jobs[group][1])}: {closes}", flush=True)
    report = {"assumed_order_latency_ms": LATENCY, "costs": {"fee": LINEAR_FEE, "extra_each_side": SLIPPAGE},
              "method": "Independent 50-USDT portfolios per UTC day. Results are sums of closed paper trades.",
              **{name: combine_days(dict(sorted(days.items())), configs) for name, days in groups.items()}}
    part = args.output.with_suffix(".part")
    part.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)+"\n", encoding="utf-8")
    part.replace(args.output)


if __name__ == "__main__":
    main()
