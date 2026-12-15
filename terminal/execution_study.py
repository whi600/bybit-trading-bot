"""Point-in-time execution and signal research on archived Bybit depth and trade events."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_FLOOR
import gzip
from heapq import heappop, heappush, merge
from itertools import count
import json
from math import exp
from pathlib import Path
from statistics import mean, median
from zipfile import ZipFile

from .capital import order_capital
from .engine import Engine, price
from .market import SYMBOLS
from .price_action import MINUTE, NAMES, PriceActionStrategy, risk_settings
from .price_action_history import DAY, DEFAULT_INPUTS, History, LOT_STEPS, PlanningMarket, STARTING, read_json, utc

STAGES = {20: "development", 23: "validation", 24: "holdout", 25: "holdout"}
GRID_MS = 2000
MAX_BOOK_AGE_MS = 1000
BOOK_GAP_MS = 2500
TAKER = .00055
MAKER = .00020
SLIP = .00010
OUT = DEFAULT_INPUTS.parent / "execution-inputs"
STRATEGIES = tuple(NAMES)
FILTERS = ("none", "flow", "cross_venue", "both")


def read_candles(symbol, label, inputs, new_inputs):
    previous = read_json(inputs / f"{symbol}-{label}.json.gz")
    extension = new_inputs / f"{symbol}-{label}-extra.json.gz"
    return previous + (read_json(extension) if extension.exists() else [])


def binance_returns(path):
    closes = {}
    with ZipFile(path) as archive, archive.open(archive.namelist()[0]) as stream:
        for line in stream:
            row = line.split(b",")
            if row[0].isdigit():
                closes[int(row[0])+MINUTE] = float(row[4])
    if len(closes) != 1440:
        raise ValueError(f"Unexpected Binance minute coverage: {path.name}")
    return {at: close / closes[at-MINUTE] - 1 for at, close in closes.items() if at-MINUTE in closes}


def book_events(path, gaps):
    latest = 0
    with ZipFile(path) as archive, archive.open(archive.namelist()[0]) as stream:
        for raw in stream:
            message = json.loads(raw)
            at = int(message["ts"])
            if at < latest:
                gaps["late_book_events"] += 1
                continue
            latest = at
            yield at, 0, message


def trade_events(path, gaps):
    # Allow timestamp ties and a small amount of file reordering. Late rows beyond
    # this window are counted, and never enter a feature or execution retroactively.
    buffer = []
    serial = count()
    latest = released = 0
    with gzip.open(path, "rb") as stream:
        header = stream.readline().strip().split(b",")
        if header[:5] != [b"timestamp", b"symbol", b"side", b"size", b"price"]:
            raise ValueError(f"Unexpected trade archive header: {path.name}")
        has_rpi = header[-1] == b"RPI"
        for line in stream:
            stamp, _, side, size, level, extra = line.split(b",", 5)
            sec, _, frac = stamp.partition(b".")
            at = int(sec)*1000 + int((frac+b"000")[:3])
            if at < released:
                gaps["late_trades"] += 1
                continue
            if side not in (b"Buy", b"Sell"):
                raise ValueError(f"Unknown aggressor side in {path.name}")
            latest = max(latest, at)
            rpi = extra.rstrip().rsplit(b",", 1)[-1] != b"0" if has_rpi else False
            heappush(buffer, (at, next(serial), 1 if side == b"Buy" else -1, float(level), float(size), rpi))
            while buffer and buffer[0][0] < latest - 1000:
                released, _, taker, price_at, quantity, flagged = heappop(buffer)
                yield released, 1, (taker, price_at, quantity, flagged)
        while buffer:
            at, _, taker, price_at, quantity, flagged = heappop(buffer)
            yield at, 1, (taker, price_at, quantity, flagged)


def apply_levels(levels, best, changes, side):
    removed_best = False
    for text_price, text_qty in changes:
        level, qty = float(text_price), float(text_qty)
        if qty > 0:
            levels[level] = qty
            if best is None or side * (level-best) > 0:
                best = level
        else:
            levels.pop(level, None)
            if level == best:
                removed_best = True
    if removed_best:
        best = (max(levels) if side > 0 else min(levels)) if levels else None
    return best


class Book:
    def __init__(self):
        self.bids, self.asks = {}, {}
        self.bid = self.ask = None
        self.at = 0
        self.update = 0
        self.flow = self.flow_abs = 0.

    def apply(self, at, row):
        values = row["data"]
        update = int(values["u"])
        snapshot = row["type"] == "snapshot" or update == 1
        if not snapshot and (not self.update or update <= self.update or at < self.at):
            return False, False
        prev_bid, prev_ask = self.bid, self.ask
        if prev_bid is not None and prev_ask is not None:
            prev_bq, prev_aq = self.bids[prev_bid], self.asks[prev_ask]
        reset = snapshot or at-self.at > BOOK_GAP_MS
        if snapshot:
            self.bids.clear()
            self.asks.clear()
            self.bid = self.ask = None
        self.bid = apply_levels(self.bids, self.bid, values["b"], 1)
        self.ask = apply_levels(self.asks, self.ask, values["a"], -1)
        if reset:
            self.flow = self.flow_abs = 0.
        elif self.bid is not None and self.ask is not None and prev_bid is not None and prev_ask is not None:
            # Cont, Kukanov and Stoikov order-flow imbalance at the best bid and ask.
            bq, aq = self.bids[self.bid], self.asks[self.ask]
            change = ((bq if self.bid >= prev_bid else 0.) - (prev_bq if self.bid <= prev_bid else 0.)
                      - (aq if self.ask <= prev_ask else 0.) + (prev_aq if self.ask >= prev_ask else 0.))
            decay = exp(-(at-self.at)/15_000)
            self.flow = self.flow*decay + change
            self.flow_abs = self.flow_abs*decay + abs(change)
        self.at, self.update = at, update
        return True, reset

    def fresh(self, at):
        return self.bid is not None and self.ask is not None and self.bid < self.ask and 0 <= at-self.at <= MAX_BOOK_AGE_MS

    def sweep(self, side, quantity):
        levels = self.asks if side == 1 else self.bids
        remaining = quantity
        value = 0.
        for level in sorted(levels, reverse=side == -1):
            fill = min(remaining, levels[level])
            value += level*fill
            remaining -= fill
            if remaining <= 1e-10:
                return value/quantity
        return None


@dataclass
class Leg:
    method: str
    side: int
    size: float
    level: float
    entry_low: float
    entry_high: float
    stop: float
    target: float
    expires: int
    boundary: float | None = None
    ahead: float = 0.
    fills: list = field(default_factory=list)
    quantity: float = 0.
    cost: float = 0.
    posted: bool = False
    closing: bool = False
    status: str = "pending"
    result: dict | None = None

    def fill(self, at, qty, level):
        if qty > 0:
            self.fills.append((at, qty, level))
            self.quantity += qty
            self.cost += qty*level
            self.status = "open"


def queue_fill(leg, amount):
    """Opposite-side prints at the order price first consume displayed queue ahead."""
    consumed = min(leg.ahead, amount)
    leg.ahead = round(leg.ahead-consumed, 12)
    fill = min(leg.size-leg.quantity, amount-consumed)
    return round(fill, 12) if fill > 1e-10 else 0.


class Replay:
    def __init__(self, symbol, start, end, history, funding, binance, latency):
        self.symbol, self.start, self.end = symbol, start, end
        self.history, self.funding, self.binance = history, funding, binance
        self.latency = latency
        self.book = Book()
        self.strategy = PriceActionStrategy(enabled=STRATEGIES)
        self.planner = Engine(PlanningMarket(), ":memory:", risk=risk_settings())
        self.minute_flow = defaultdict(lambda: [0., 0.])
        self.diagnostics = Counter()
        self.clock = start + GRID_MS
        self.scan_at = None
        self.setups = ()
        self.candidates = []
        self.selected = set()
        self.scheduled = []
        self.serial = count()
        self.pending = defaultdict(list)
        self.waiting = {}
        self.active = {}

    def schedule(self, at, action, leg):
        heappush(self.scheduled, (at, next(self.serial), action, leg))

    def plan(self, setup, decision, at):
        risk = self.planner.risk
        bid, ask = price(self.book.bid), price(self.book.ask)
        mid = (ask+bid)/2
        low, high, stop, target = self.planner._plan_levels(decision.action,
                                                            {"bid": bid, "ask": ask}, price(decision.stop_loss))
        side = setup.side
        worst = high if side == 1 else low
        unit_risk = side*(worst-stop) + worst*self.planner._quote_cost_rate(bid, ask, mid)
        cap = order_capital(high, STARTING.leverage, risk.fee_rate, side)
        step = LOT_STEPS[self.symbol]
        units = min(STARTING.balance/cap, risk.max_trade_loss/unit_risk, risk.quote_notional/high)
        units = (units/step).to_integral_value(rounding=ROUND_FLOOR)*step
        if units < step or units*mid < 5:
            raise ValueError("Below minimum size")
        b = at // MINUTE * MINUTE
        signed, volume = self.minute_flow[b-MINUTE]
        ofi = self.book.flow/self.book.flow_abs if self.book.flow_abs else 0.
        taker_flow = signed/volume if volume else None
        latest = self.history.minute.get(b-MINUTE)
        previous = self.history.minute.get(b-2*MINUTE)
        external = self.binance.get(b)
        lead = external - (latest["close"]/previous["close"] - 1) if external is not None and latest and previous else None
        features = {"ofi": ofi, "trade_imbalance": taker_flow, "binance_return": external, "relative_move": lead,
                    "flow_agrees": side*ofi >= .10 and taker_flow is not None and side*taker_flow > 0,
                    "cross_agrees": lead is not None and side*external > 0 and side*lead >= .00010}
        legs = {}
        for method in ("market", "limit"):
            leg = Leg(method, side, float(units), float(bid if side == 1 else ask), float(low), float(high),
                      float(stop), float(target), at+risk.signal_ttl_seconds*1000, decision.invalidation_price)
            legs[method] = leg
            self.schedule(at+self.latency, "enter", leg)
        self.candidates.append({"strategy": setup.strategy, "symbol": self.symbol, "at": at, "side": side,
                                "setup": setup.key, "reference_mid": float(mid), "features": features, "legs": legs})

    def scan(self, at):
        if at + 5*MINUTE >= self.end or not self.book.fresh(at):
            return
        minute = at//MINUTE
        if minute != self.scan_at:
            self.scan_at = minute
            self.setups, _ = self.strategy.scan(self.symbol, self.history.closed(at), at)
        snapshot = {"fresh": True, "bid": self.book.bid, "ask": self.book.ask, "snapshot_at_ms": at}
        matches = defaultdict(list)
        for setup in self.setups:
            decision = self.strategy.consider(setup, snapshot)
            if decision:
                matches[setup.strategy].append((setup, decision))
        for candidates in matches.values():
            if len({item[0].side for item in candidates}) != 1:
                continue
            setup, decision = max(candidates, key=lambda item: item[0].event_at)
            if setup.key in self.selected:
                continue
            self.selected.add(setup.key)
            try:
                self.plan(setup, decision, at)
            except ValueError:
                self.diagnostics["signal_risk_rejected"] += 1

    def cancel(self, leg, status):
        leg.posted = False
        self.waiting.pop(id(leg), None)
        if not leg.quantity:
            leg.status = status

    def order_arrival(self, at, leg):
        if not self.book.fresh(at):
            self.cancel(leg, "no_entry_book")
            return
        exit_quote = self.book.bid if leg.side == 1 else self.book.ask
        if (leg.side*(exit_quote-leg.stop) <= 0 or leg.side*(exit_quote-leg.target) >= 0
                or (leg.boundary is not None and leg.side*(exit_quote-leg.boundary) <= 0)):
            self.cancel(leg, "levels_invalid_at_arrival")
            return
        if leg.method == "market":
            execution = self.book.sweep(leg.side, leg.size)
            if execution is None:
                self.cancel(leg, "insufficient_market_depth")
                return
            execution *= 1+leg.side*SLIP
            if not leg.entry_low <= execution <= leg.entry_high:
                self.cancel(leg, "entry_drift")
                return
            leg.fill(at, leg.size, execution)
            self.active[id(leg)] = leg
            return
        opposite = self.book.ask if leg.side == 1 else self.book.bid
        if leg.side*(leg.level-opposite) >= 0:
            self.cancel(leg, "post_only_cross")
            return
        levels = self.book.bids if leg.side == 1 else self.book.asks
        if leg.side*(leg.level-(min(levels) if leg.side == 1 else max(levels))) < 0:
            self.cancel(leg, "outside_visible_depth")
            return
        leg.ahead = levels.get(leg.level, 0.)
        leg.posted = True
        leg.status = "resting"
        self.waiting[id(leg)] = leg
        self.pending[leg.side, leg.level].append(leg)
        self.schedule(leg.expires, "expire", leg)

    def public_trade(self, at, data):
        side, level, qty, rpi = data
        flow = self.minute_flow[at//MINUTE*MINUTE]
        flow[0] += side*qty
        flow[1] += qty
        key = -side, level
        orders = self.pending.get(key)
        if not orders or rpi or not self.book.fresh(at):
            return
        remaining = []
        for leg in orders:
            if leg.posted and at < leg.expires:
                size = queue_fill(leg, qty)
                leg.fill(at, size, level)
                if size > 0:
                    self.active[id(leg)] = leg
                if leg.quantity+1e-10 < leg.size:
                    remaining.append(leg)
                else:
                    leg.posted = False
                    self.waiting.pop(id(leg), None)
        if remaining:
            self.pending[key] = remaining
        else:
            del self.pending[key]

    def settlement(self, leg, until):
        fee = 0.
        for time, qty, _ in leg.fills:
            for at, rate, mark in self.funding:
                if time < at <= until:
                    fee -= leg.side*qty*mark*rate
        return fee

    def close(self, at, leg, reason):
        exit_price = self.book.sweep(-leg.side, leg.quantity) if self.book.fresh(at) else None
        if exit_price is None:
            leg.status = "unknown_exit"
        else:
            exit_price *= 1-leg.side*SLIP
            fee = leg.cost*(MAKER if leg.method == "limit" else TAKER) + exit_price*leg.quantity*TAKER
            funding = self.settlement(leg, at)
            net = leg.side*(exit_price*leg.quantity-leg.cost) - fee + funding
            leg.result = {"exit_at": at, "reason": reason, "exit_price": exit_price, "net": net,
                          "fees": fee, "funding": funding}
            leg.status = "marked" if reason == "end_mark" else "closed"
        self.active.pop(id(leg), None)

    def book_update(self, at, row):
        old_at = self.book.at
        changed, reset = self.book.apply(at, row)
        if not changed:
            self.diagnostics["discarded_book_events"] += 1
            return
        if reset:
            for leg in list(self.waiting.values()):
                self.cancel(leg, "queue_reset")
            self.pending.clear()
            if old_at and at-old_at > BOOK_GAP_MS:
                self.diagnostics["book_gaps"] += 1
                for leg in self.active.values():
                    leg.status = "unknown_book_gap"
                    leg.closing = False
                self.active.clear()
        if not self.book.fresh(at):
            return
        for leg in list(self.waiting.values()):
            level = self.book.bid if leg.side == 1 else self.book.ask
            if leg.boundary is not None and leg.side*(level-leg.boundary) <= 0:
                self.cancel(leg, "setup_invalidated")
        self.check_exits(at)

    def check_exits(self, at):
        for leg in self.active.values():
            if leg.closing:
                continue
            level = self.book.bid if leg.side == 1 else self.book.ask
            reason = "SL" if leg.side*(level-leg.stop) <= 0 else "TP" if leg.side*(level-leg.target) >= 0 else None
            if reason:
                self.cancel(leg, "closed")
                leg.closing = True
                self.schedule(at+self.latency, reason, leg)

    def advance_clock(self, before):
        while self.clock < before or (self.scheduled and self.scheduled[0][0] < before):
            if self.clock < before and (not self.scheduled or self.clock < self.scheduled[0][0]):
                self.scan(self.clock)
                self.clock += GRID_MS
                continue
            at, _, action, leg = heappop(self.scheduled)
            self.process_order(at, action, leg)

    def process_order(self, at, action, leg):
        if action == "enter":
            self.order_arrival(at, leg)
        elif action == "expire":
            if leg.posted:
                self.cancel(leg, "expired_unfilled")
        elif leg.closing:
            self.close(at, leg, action)

    def run(self, book_path, trades_path):
        try:
            # Book events precede prints at a tied timestamp. All tied exchange events
            # precede a hypothetical order arriving at that timestamp.
            for at, kind, payload in merge(book_events(book_path, self.diagnostics), trade_events(trades_path, self.diagnostics),
                                           key=lambda event: (event[0], event[1])):
                if at < self.start:
                    continue
                if at >= self.end:
                    break
                self.advance_clock(at)
                if kind == 0:
                    self.book_update(at, payload)
                    self.diagnostics["book_events"] += 1
                else:
                    self.public_trade(at, payload)
                    self.diagnostics["trade_events"] += 1
            self.advance_clock(self.end)
            for leg in list(self.active.values()):
                self.close(self.end, leg, "end_mark")
            for row in self.candidates:
                for method, leg in row.pop("legs").items():
                    row[method] = self.describe_leg(leg)
            return self.candidates, dict(self.diagnostics)
        finally:
            self.planner.close()

    @staticmethod
    def describe_leg(leg):
        return {"status": leg.status, "quantity": leg.quantity, "requested": leg.size,
                "filled_at": leg.fills[0][0] if leg.fills else None,
                "entry": leg.cost/leg.quantity if leg.quantity else None,
                "fixed_target": leg.target, "initial_stop": leg.stop, **(leg.result or {})}


def study_day(job):
    day, symbol, inputs, extra, latency = job
    start = utc(f"2026-11-{day:02d}")
    root = inputs if day in (20, 23) else extra
    history = History(read_candles(symbol, "linear-1", inputs, extra))
    rates = read_candles(symbol, "funding", inputs, extra)
    marks = {row[0]: row[1] for row in read_candles(symbol, "mark-60", inputs, extra)}
    funding = [(at, rate, marks[at]) for at, rate in rates if start <= at < start+DAY]
    other = binance_returns(extra/f"binance-{symbol}-{day}.zip")
    replay = Replay(symbol, start, start+DAY, history, funding, other, latency)
    signals, diagnostics = replay.run(root/f"{symbol}-book-{day}.zip", root/f"{symbol}-trades-{day}.csv.gz")
    if not diagnostics.get("book_events") or not diagnostics.get("trade_events"):
        raise ValueError(f"Empty raw archive for {symbol}, {day}")
    return day, symbol, signals, diagnostics


def covered(row):
    return all(not row[method]["status"].startswith("unknown_") and row[method]["status"] != "no_entry_book"
               for method in ("market", "limit"))


def accepted(row, rule):
    features = row["features"]
    return (rule == "none" or rule == "flow" and features["flow_agrees"]
            or rule == "cross_venue" and features["cross_agrees"]
            or rule == "both" and features["flow_agrees"] and features["cross_agrees"])


def metrics(rows, method, rule):
    valid = [row for row in rows if covered(row)]
    selected = [row for row in valid if accepted(row, rule)]
    outcomes = [row[method] for row in selected]
    filled = [outcome for outcome in outcomes if outcome["quantity"] > 0]
    closed = [outcome for outcome in filled if outcome["status"] == "closed"]
    marked = [outcome for outcome in filled if outcome["status"] == "marked"]
    realized = sum(row["net"] for row in closed)
    net = realized + sum(row["net"] for row in marked)
    extra_fee = .0002 * sum(row["quantity"]*(row["entry"]+row["exit_price"]) for row in (*closed, *marked))
    latencies = [row[method]["filled_at"]-row["at"] for row in selected if row[method]["quantity"] > 0]
    return {"signals": len(rows), "comparable_signals": len(valid), "excluded_data": len(rows)-len(valid),
            "selected_signals": len(selected), "fills": len(filled), "partial": sum(row["quantity"]+1e-10 < row["requested"] for row in filled),
            "fill_rate": len(filled)/len(selected) if selected else None, "closed": len(closed),
            "wins": sum(row["net"] > 0 for row in closed), "open_marked": len(marked),
            "realized_usdt": round(realized, 6), "marked_usdt": round(net-realized, 6),
            "net_usdt": round(net, 6), "net_after_extra_2bps_per_side_usdt": round(net-extra_fee, 6),
            "net_per_original_signal_usdt": round(net/len(valid), 8) if valid else None,
            "mean_net_per_fill_usdt": round(net/len(filled), 8) if filled else None,
            "fees_usdt": round(sum(row["fees"] for row in (*closed, *marked)), 6),
            "median_fill_delay_ms": median(latencies) if latencies else None,
            "outcomes": dict(Counter(row["status"] for row in outcomes))}


def return_study(rows, histories):
    """Matched-clock controls for fixed pattern rules, inspired by Lo et al."""
    groups = defaultdict(list)
    for row in rows:
        t = row["at"]
        minute = (t+MINUTE-1)//MINUTE*MINUTE
        history = histories[row["symbol"]].minute
        control = minute+30*MINUTE
        end = (t//DAY+1)*DAY
        starting = history.get(control)
        if starting is None:
            continue
        for horizon in (1, 5, 15):
            target, control_target = minute+horizon*MINUTE, control+horizon*MINUTE
            if control_target >= end or target not in history or control_target not in history:
                continue
            actual = (history[target]["open"]/row["reference_mid"]-1)*10_000*row["side"]
            comparison = (history[control_target]["open"]/starting["open"]-1)*10_000*row["side"]
            groups[row["strategy"], horizon].append((actual, comparison, (target-t)/1000))
    return {name: {str(h): {"n": len(data), "strategy_bps": round(mean(a for a, _, _ in data), 4),
                           "matched_clock_bps": round(mean(b for _, b, _ in data), 4),
                           "difference_bps": round(mean(a-b for a,b,_ in data), 4),
                           "mean_elapsed_seconds": round(mean(elapsed for _,_,elapsed in data), 1)}
                   for (n,h), data in groups.items() if n == name}
            for name in STRATEGIES}


def summarize(jobs, histories):
    phases = defaultdict(list)
    day_results = {}
    diagnostics = {}
    for day, symbol, rows, coverage in sorted(jobs):
        phases[STAGES[day]].extend(rows)
        day_results.setdefault(str(day), []).extend(rows)
        diagnostics[f"2026-11-{day:02d}/{symbol}"] = coverage

    def by_config(source):
        return {code: {f"{method}:{rule}": metrics([row for row in source if row["strategy"] == code], method, rule)
                       for method in ("market", "limit") for rule in FILTERS}
                for code in STRATEGIES}

    stages = {phase: by_config(rows) for phase, rows in phases.items()}
    selection = {}
    for name, configurations in stages.get("development", {}).items():
        viable = [(key, data) for key, data in configurations.items() if data["fills"] >= 5 and data["net_usdt"] > 0]
        if not viable:
            selection[name] = {"status": "no_positive_development_configuration"}
            continue
        chosen, _ = max(viable, key=lambda row: row[1]["net_per_original_signal_usdt"])
        v = stages.get("validation", {}).get(name, {}).get(chosen)
        h = stages.get("holdout", {}).get(name, {}).get(chosen)
        status = "passed_validation" if v and v["fills"] >= 3 and v["net_usdt"] > 0 else "failed_validation"
        selection[name] = {"configuration_chosen_on_development": chosen, "status": status,
                           "validation": v, "holdout": h}
    return {"sources": {"book": "Bybit public orderbook.200 archives", "trades": "Bybit public executed trades",
                        "cross_venue": "Binance USD-M 1m closed futures candles"},
            "phases_by_day_utc": STAGES, "starts_with_usdt_per_signal": float(STARTING.balance),
            "leverage": STARTING.leverage, "maker_fee": MAKER, "taker_fee": TAKER, "market_slippage": SLIP,
            "grid_ms": GRID_MS,
            "method": {"signals": "Independent matched virtual attempts using the same point-in-time Price Action setup, size, SL and TP. No timer.",
                       "fees": "Market or maker entry fee, taker exit fee, extra market slippage and archived funding for executed quantity.",
                       "limit": "Post-only at the initial best same-side price, at most 45s, displayed quantity ahead, no cancellation credits. Real opposite-side prints at the exact level model fills. The unfilled remainder is cancelled when the setup boundary fails. Partial positions are retained.",
                       "market": "Walk the observed depth at order arrival and exit, plus configured slippage and entry band.",
                       "comparison": "Independent signal outcomes, not a compounding account or concurrent allocations. An unfilled valid order contributes zero. End-of-day open position is marked separately. Unobservable pair outcomes are excluded from both methods.",
                       "features": "Signed 15-second EWMA best-level OFI >= 0.10 and same-sign taker flow from the last completed minute; Binance must move in the signal direction and exceed Bybit signed return by at least 1bp.",
                       "conditional_returns": "Directional mid-price move to the first minute opening at least 1/5/15 minutes later. Control follows 30 minutes after the following minute boundary, in the original signal direction; elapsed time is reported.",
                       "selection": "Choose only on 20 Nov with >=5 fills and positive net, check on 23 Nov >=3 fills and positive net, then evaluate on 24–25 Nov without adjusting rules.",
                       "scope": "Small counterfactual order. No exchange-internal queue IDs, venue response logs, order-book market impact forecast or production capital usage."},
            "archive_diagnostics": diagnostics, "selection": selection, "stages": stages,
            "days": {day: by_config(rows) for day, rows in day_results.items()},
            "conditional_returns": {phase: return_study(rows, histories) for phase, rows in phases.items()},
            "signals": {phase: rows for phase, rows in phases.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--extra", type=Path, default=OUT)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--days", nargs="+", type=int, choices=tuple(STAGES), default=tuple(STAGES))
    parser.add_argument("--latency-ms", type=int, default=300)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if not 0 < args.latency_ms <= 5000 or not 1 <= args.workers <= 12:
        parser.error("Ожидается задержка 1–5000 мс и 1–12 рабочих процессов.")
    tasks = [(day, symbol, args.inputs, args.extra, args.latency_ms) for day in sorted(set(args.days)) for symbol in SYMBOLS]
    results = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for future in as_completed([pool.submit(study_day, task) for task in tasks]):
            day, symbol, signals, diagnostics = future.result()
            print(f"2026-11-{day:02d} {symbol}: {len(signals)} сигналов, {diagnostics['book_events']} обновлений, "
                  f"{diagnostics['trade_events']} сделок", flush=True)
            results.append((day, symbol, signals, diagnostics))
    history = {symbol: History(read_candles(symbol, "linear-1", args.inputs, args.extra)) for symbol in SYMBOLS}
    report = summarize(results, history)
    report["assumed_order_latency_ms"] = args.latency_ms
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".part")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    temporary.replace(args.output)


if __name__ == "__main__":
    main()
