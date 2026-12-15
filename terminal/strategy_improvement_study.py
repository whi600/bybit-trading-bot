"""Paired ETHUSDT replay of signal source, cost gating, and alternative exits."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from heapq import heappop, heappush
import json
from pathlib import Path
from statistics import mean, median

from .capital import order_capital
from .engine import price
from .execution_study import (
    DEFAULT_INPUTS, MAKER, SLIP, TAKER, Leg, Replay, binance_returns,
)
from .price_action import MINUTE, PriceActionStrategy, true_ranges
from .price_action_history import DAY, History, LOT_STEPS, STARTING, read_json, utc

SYMBOL = "ETHUSDT"
PHASE = {13: "development", 14: "development", 15: "validation", 16: "validation",
         17: "holdout", 18: "holdout", 19: "holdout", 21: "holdout", 22: "holdout"}
POLICIES = ("market_3r", "market_2r", "limit_tp_3r", "trail_3r")
GROUPS = ("s07", "binance", "s07_and_binance")
TICK = Decimal("0.01")
ATR_LENGTH = 14
COST_BUFFER_BPS = 2.
MIN_PAST_CLOSED = 12
MAX_PAST_CLOSED = 40
INPUTS = DEFAULT_INPUTS.parent / "eth-recheck-inputs"


@dataclass
class ExitLeg(Leg):
    policy: str = "market_3r"
    initial_stop: float = 0.
    entry_mid: float = 0.
    peak_move: float = 0.
    trail_activated_at: int | None = None
    target_ready: bool = False
    target_posted: bool = False
    target_ahead: float | None = None
    qty_exit: float = 0.
    qty_maker: float = 0.
    value_exit: float = 0.
    ref_exit: float = 0.
    trading_fees: float = 0.
    funding_pnl: float = 0.

    @property
    def remaining(self):
        return self.quantity - self.qty_exit


def round_target(value, side):
    return float(value.quantize(TICK, rounding=ROUND_CEILING if side > 0 else ROUND_FLOOR))


class ImprovementReplay(Replay):
    def __init__(self, day, history, funding, binance, latency):
        start = utc(f"2026-11-{day:02d}")
        super().__init__(SYMBOL, start, start + DAY, history, funding, binance, latency)
        self.strategy = PriceActionStrategy(enabled=("S07",))
        self.binance_seen = None
        self.context = None
        self.targets = defaultdict(list)
        self.last_checked = None

    def scan(self, at):
        if at + 5*MINUTE >= self.end or not self.book.fresh(at):
            return
        minute = at // MINUTE * MINUTE
        if minute != self.scan_at:
            self.scan_at = minute
            windows = self.history.closed(at)
            self.setups, _ = self.strategy.scan(SYMBOL, windows, at)
            bars = windows["1"][-ATR_LENGTH-1:]
            self.context = None
            if len(bars) != ATR_LENGTH+1 or any(bar["time"] != minute-(len(bars)-i)*MINUTE for i, bar in enumerate(bars)):
                return
            atr = mean(true_ranges(bars))
            if atr <= 0:
                return
            external = self.binance.get(minute)
            own = bars[-1]["close"] / bars[-2]["close"] - 1
            delta = external - own if external is not None else 0.
            cross = 1 if external is not None and external > 0 and delta >= .0001 else (
                -1 if external is not None and external < 0 and delta <= -.0001 else 0)
            self.context = atr, cross, delta
        if self.context is None:
            return
        atr, cross, delta = self.context
        if cross and self.binance_seen != minute:
            self.binance_seen = minute
            self.add_candidate(at, "binance", cross, f"binance:{minute}:{cross}", atr, delta, True)
        snapshot = {"fresh": True, "bid": self.book.bid, "ask": self.book.ask, "snapshot_at_ms": at}
        candidates = [item for item in self.setups if self.strategy.consider(item, snapshot)]
        if len({item.side for item in candidates}) == 1:
            setup = max(candidates, key=lambda value: value.event_at)
            if setup.key not in self.selected:
                self.selected.add(setup.key)
                self.add_candidate(at, "s07", setup.side, setup.key, atr, delta, cross == setup.side)

    def add_candidate(self, at, family, side, key, atr, delta, cross_agrees):
        bid, ask = price(self.book.bid), price(self.book.ask)
        mid = (bid+ask)/2
        action = "LONG" if side > 0 else "SHORT"
        quote = {"bid": bid, "ask": ask}
        anchor = bid if side > 0 else ask
        risk = self.planner.risk
        try:
            low, high, stop, target_3 = self.planner._plan_levels(action, quote, anchor-side*price(atr))
            worst = high if side > 0 else low
            cost = worst*self.planner._quote_cost_rate(bid, ask, mid)
            unit_risk = side*(worst-stop)+cost
            target_2 = worst+side*(2*unit_risk+cost)
            cap = order_capital(high, STARTING.leverage, risk.fee_rate, side)
            step = LOT_STEPS[SYMBOL]
            units = min(STARTING.balance/cap, risk.max_trade_loss/unit_risk, risk.quote_notional/high)
            units = (units/step).to_integral_value(rounding=ROUND_FLOOR)*step
            if units < step or units*mid < 5:
                raise ValueError("Недостаточный объём")
        except ValueError:
            self.diagnostics["signal_risk_rejected"] += 1
            return
        legs = {}
        for policy in POLICIES:
            target = target_2 if policy == "market_2r" else target_3
            leg = ExitLeg("market", side, float(units), 0., float(low), float(high), float(stop),
                          round_target(target, side), at+45_000, policy=policy, initial_stop=float(stop))
            legs[policy] = leg
            self.schedule(at+self.latency, "enter", leg)
        current_spread = float((ask-bid)/mid*10_000)
        self.candidates.append({"at": at, "source": family, "side": side, "setup": key, "cross_agrees": cross_agrees,
                                "relative_move_bps": delta*10_000, "atr_bps": atr/float(mid)*10_000,
                                "estimated_cost_bps": current_spread + 2*(TAKER+SLIP)*10_000,
                                "legs": legs})

    def order_arrival(self, at, leg):
        super().order_arrival(at, leg)
        if not leg.quantity:
            return
        leg.entry_mid = (self.book.bid+self.book.ask)/2
        self.last_checked = None
        if leg.policy == "limit_tp_3r":
            self.schedule(at+self.latency, "post_target", leg)

    def post_target(self, at, leg):
        if leg.status != "open" or leg.closing or leg.target_posted or not self.book.fresh(at):
            return
        opposite = self.book.bid if leg.side > 0 else self.book.ask
        if leg.side*(opposite-leg.target) >= 0:
            # A crossed post-only price cannot be treated as a maker fill.
            return
        visible = self.visible_target_queue(leg)
        if visible is not None:
            leg.target_ahead = max(leg.target_ahead or 0., visible)
        leg.target_posted = True
        self.targets[leg.side, leg.target].append(leg)

    def visible_target_queue(self, leg):
        levels = self.book.asks if leg.side > 0 else self.book.bids
        outer = max(levels) if leg.side > 0 else min(levels)
        return levels.get(leg.target, 0.) if leg.side*(leg.target-outer) <= 0 else None

    def process_order(self, at, action, leg):
        if action == "post_target":
            leg.target_ready = True
            self.post_target(at, leg)
        else:
            super().process_order(at, action, leg)

    def public_trade(self, at, data):
        side, level, quantity, rpi = data
        # Features come from sealed Binance/Bybit minutes in this study.
        if not self.targets or rpi or not self.book.fresh(at):
            return
        for key in tuple(self.targets):
            resting_side, target = key
            through = side*(level-target)
            if side != resting_side or through < 0:
                continue
            still_resting = []
            for leg in self.targets[key]:
                if not leg.target_posted or leg.closing or leg.status != "open":
                    continue
                if through > 0:
                    # The aggressor reached worse prices after exhausting this price.
                    leg.target_ahead = 0.
                elif leg.target_ahead is None:
                    leg.target_ahead = self.visible_target_queue(leg)
                if leg.target_ahead is not None:
                    used_ahead = min(quantity, leg.target_ahead)
                    leg.target_ahead = round(leg.target_ahead-used_ahead, 12)
                    fill = min(leg.remaining, quantity-used_ahead)
                    if fill > 1e-10:
                        self.record_exit(at, leg, round(fill, 12), target, maker=True)
                    if leg.remaining <= 1e-10:
                        self.finish(at, leg, "TP_limit")
                        continue
                still_resting.append(leg)
            if still_resting:
                self.targets[key] = still_resting
            else:
                self.targets.pop(key)

    def book_update(self, at, row):
        if (row["type"] == "snapshot" or int(row["data"]["u"]) == 1) and self.targets:
            # On a replacement snapshot the exact queue sequence is unknown.
            # Retain the old queue ahead and rebuild against newly visible size.
            for orders in self.targets.values():
                for leg in orders:
                    leg.target_posted = False
            self.targets.clear()
            self.last_checked = None
        super().book_update(at, row)

    def check_exits(self, at):
        top = self.book.bid, self.book.ask
        if top == self.last_checked:
            return
        self.last_checked = top
        for leg in self.active.values():
            if leg.closing:
                continue
            executable = top[0] if leg.side > 0 else top[1]
            if leg.side*(executable-leg.stop) <= 0:
                self.trigger(at, leg, "TRAIL" if leg.trail_activated_at is not None else "SL")
            elif leg.policy != "limit_tp_3r" and leg.side*(executable-leg.target) >= 0:
                self.trigger(at, leg, "TP_market")
            elif leg.policy == "limit_tp_3r" and leg.target_ready and not leg.target_posted:
                self.post_target(at, leg)
            elif leg.policy == "trail_3r":
                self.trailing(at, leg, executable)

    def trigger(self, at, leg, reason):
        leg.target_posted = False
        leg.closing = True
        self.schedule(at+self.latency, reason, leg)

    def trailing(self, at, leg, quote):
        entry = leg.cost/leg.quantity
        progress = leg.side*(quote-entry)
        if progress <= leg.peak_move:
            return
        leg.peak_move = progress
        stop = entry + leg.side * progress * (2/3)
        if leg.side*(stop-leg.stop) <= 0:
            return
        exit_price = stop*(1-leg.side*SLIP)
        open_notional, close_notional = leg.cost, exit_price*leg.quantity
        net_floor = leg.side*(close_notional-open_notional)-TAKER*(open_notional+close_notional)+self.settlement(leg, at)
        if net_floor >= open_notional*COST_BUFFER_BPS/10_000:
            if leg.trail_activated_at is None:
                leg.trail_activated_at = at
            leg.stop = stop

    def record_exit(self, at, leg, qty, value, *, maker):
        leg.qty_exit += qty
        if maker:
            leg.qty_maker += qty
        leg.value_exit += qty*value
        midpoint = (self.book.bid+self.book.ask)/2
        leg.ref_exit += qty*midpoint
        leg.trading_fees += qty*value*(MAKER if maker else TAKER)
        opened = leg.fills[0][0]
        leg.funding_pnl -= leg.side * qty * sum(mark*rate for time, rate, mark in self.funding if opened < time <= at)

    def close(self, at, leg, reason):
        qty = leg.remaining
        leg.target_posted = False
        executed = self.book.sweep(-leg.side, qty) if self.book.fresh(at) else None
        if executed is None:
            leg.status = "unknown_exit"
            self.active.pop(id(leg), None)
            return
        self.record_exit(at, leg, qty, executed*(1-leg.side*SLIP), maker=False)
        self.finish(at, leg, reason)

    def finish(self, at, leg, reason):
        fees = leg.cost*TAKER + leg.trading_fees
        result = leg.side*(leg.value_exit-leg.cost)-fees+leg.funding_pnl
        leg.target_posted = False
        leg.status = "marked" if reason == "end_mark" else "closed"
        leg.result = {"exit_at": at, "reason": reason, "exit_price": leg.value_exit/leg.quantity,
                      "gross_bps": leg.side*(leg.ref_exit/(leg.quantity*leg.entry_mid)-1)*10_000,
                      "net": result, "fees": fees, "funding": leg.funding_pnl, "maker_exit_qty": leg.qty_maker,
                      "trail_activated_at": leg.trail_activated_at, "exit_stop": leg.stop}
        self.active.pop(id(leg), None)

    @staticmethod
    def describe_leg(leg):
        details = Replay.describe_leg(leg)
        details["initial_stop"] = leg.initial_stop
        return details


def day_replay(job):
    day, inputs, raw, latency = job
    history = History(read_json(inputs / f"{SYMBOL}-linear-1.json.gz"))
    marks = {row[0]: row[1] for row in read_json(inputs / f"{SYMBOL}-mark-60.json.gz")}
    left = utc(f"2026-11-{day:02d}")
    funding = [(at, rate, marks[at]) for at, rate in read_json(inputs / f"{SYMBOL}-funding.json.gz")
               if left <= at < left + DAY]
    if not funding:
        raise ValueError(f"Нет ставок фандинга для {day} ноября")
    other = binance_returns(raw / f"binance-{day}.zip")
    replay = ImprovementReplay(day, history, funding, other, latency)
    rows, diagnostics = replay.run(raw / f"book-{day}.zip", raw / f"trades-{day}.csv.gz")
    if not diagnostics.get("book_events") or not diagnostics.get("trade_events"):
        raise ValueError(f"Архив {day} ноября пуст")
    return day, rows, diagnostics


def memberships(row):
    if row["source"] == "s07" and row["cross_agrees"]:
        return ("s07", "s07_and_binance")
    return (row["source"],)


def set_cost_filter(rows):
    samples = defaultdict(lambda: deque(maxlen=MAX_PAST_CLOSED))
    due = []
    for sequence, row in enumerate(sorted(rows, key=lambda row: (row["at"], row["setup"]))):
        at, side = row["at"], row["side"]
        while due and due[0][0] < at:
            _, _, group, labels_side, gross_bps = heappop(due)
            samples[group, labels_side].append(gross_bps)
        row["cost_filter"] = {}
        groups = memberships(row)
        for group in groups:
            history = samples[group, side]
            expected = mean(history) if history else None
            minimum = row["estimated_cost_bps"] + COST_BUFFER_BPS
            row["cost_filter"][group] = {"previous_closed": len(history), "expected_gross_bps": expected,
                                         "minimum_move_bps": minimum,
                                         "passes": len(history) >= MIN_PAST_CLOSED and expected >= minimum}
        label = row["market_3r"]
        if label["status"] == "closed":
            for group in groups:
                heappush(due, (label["exit_at"], sequence, group, side, label["gross_bps"]))


def valid(row):
    return all(not row[name]["status"].startswith("unknown_") and row[name]["status"] != "no_entry_book" for name in POLICIES)


def metrics(rows, group, policy, use_cost_filter):
    comparable = [row for row in rows if valid(row)]
    chosen = [row for row in comparable if not use_cost_filter or row["cost_filter"][group]["passes"]]
    results = [row[policy] for row in chosen if row[policy]["quantity"] > 0]
    closed = [row for row in results if row["status"] == "closed"]
    marks = [row for row in results if row["status"] == "marked"]
    realized = sum(row["net"] for row in closed)
    marked = sum(row["net"] for row in marks)
    return {"signals": len(rows), "comparable": len(comparable), "passed_cost_gate": len(chosen) if use_cost_filter else None,
            "entries": len(results), "closed": len(closed), "wins": sum(row["net"] > 0 for row in closed),
            "marked": len(marks), "maker_tp_partial_or_full": sum(row["maker_exit_qty"] > 0 for row in results),
            "trails_activated": sum(row["trail_activated_at"] is not None for row in results),
            "realized_usdt": round(realized, 6), "marked_usdt": round(marked, 6), "net_usdt": round(realized+marked, 6),
            "net_per_original_signal_usdt": round((realized+marked)/len(comparable), 8) if comparable else None,
            "fees_usdt": round(sum(row["fees"] for row in results),6),
            "median_seconds_held": round(median((row["exit_at"]-row["filled_at"])/1000 for row in results),1) if results else None,
            "reasons": dict(Counter(row["reason"] for row in results))}


def by_group(rows):
    groups = {name: [row for row in rows if name in memberships(row)] for name in GROUPS}
    return {key: {f"{policy}:{gate}": metrics(bucket, key, policy, gate == "cost")
                  for policy in POLICIES for gate in ("all", "cost")}
            for key, bucket in groups.items()}


def summarize(days, latency):
    phases = defaultdict(list)
    for day, rows, _ in days:
        phases[PHASE[day]].extend(rows)
    set_cost_filter([row for _, rows, _ in days for row in rows])
    stages = {phase: by_group(rows) for phase, rows in phases.items()}
    selection = {}
    for group, variants in stages.get("development", {}).items():
        viable = [(config, result) for config, result in variants.items() if result["closed"] >= 5 and result["net_usdt"] > 0]
        if not viable:
            selection[group] = {"status": "no_positive_development_configuration"}
            continue
        config, _ = max(viable, key=lambda item: item[1]["net_per_original_signal_usdt"])
        check = stages.get("validation", {}).get(group, {}).get(config)
        held = stages.get("holdout", {}).get(group, {}).get(config)
        status = "passed_validation" if check and check["closed"] >= 3 and check["net_usdt"] > 0 else "failed_validation"
        selection[group] = {"configuration": config, "status": status, "validation": check, "holdout": held}
    return {"symbol": SYMBOL, "phases_by_day_utc": PHASE, "assumed_order_latency_ms": latency,
            "balance_for_sizing_usdt": float(STARTING.balance), "leverage": STARTING.leverage, "price_tick": str(TICK),
            "fees": {"maker": MAKER, "taker": TAKER, "slippage_per_market_execution": SLIP},
            "method": {"s07": "False breakout from the Price Action module, evaluated on a 2s grid.",
                       "binance": "First eligible grid after a Binance minute closes in the signal direction and moves >=1bp more than the corresponding Bybit minute.",
                       "s07_and_binance": "Subset of S07 signals with a confirming Binance direction. One-minute bars are only used after closing.",
                       "risk": "Same entry sizing, 1 ATR M1 initial stop, fixed outward-rounded TP levels and initial planned net 2R/3R. No time exit. Each signal is an independent virtual trial.",
                       "limit_target": "Post-only at the original 3R target when passive. Opposite prints at the target consume known queue first. Prints through the resting price fill at most their own volume at the target price. Partial fills reduce remaining stop size.",
                       "trail": "Same 3R target. Ratchet initially disabled. Allow one third of maximum favourable movement once the proposed stop covers estimated execution costs, funding to date and a 2bp buffer.",
                       "cost_gate": "Mean gross directional move of the last 40 observed closed 3R control trials within the same source/direction, minimum 12; only labels strictly before the signal. Compare with current spread, round-trip fees/slippage and a 2bp buffer.",
                       "results": "Marked positions are separate and counted in the secondary total. Unknown data excludes that signal from every exit variant. Skipped opportunities count zero. Filtering quality is measured per original signal.",
                       "selection": "Fixed variants. Select on 13–14 Nov with at least 5 closed trades and positive net, validate on 15–16 Nov with at least 3 closed trades and positive net, measure untouched exit-study days 17–19 and 21–22 Nov."},
            "diagnostics": {str(day): diagnostics for day, _, diagnostics in days}, "selection": selection,
            "stages": stages, "days": {str(day): by_group(rows) for day, rows, _ in days}, "signals": dict(phases)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--raw", type=Path, default=INPUTS)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--days", nargs="+", type=int, choices=tuple(PHASE), default=tuple(PHASE))
    parser.add_argument("--latency-ms", type=int, default=300)
    parser.add_argument("--workers", type=int, default=5)
    args = parser.parse_args()
    if not 0 < args.latency_ms <= 5000 or not 1 <= args.workers <= 12:
        parser.error("Ожидается задержка 1–5000 мс и 1–12 рабочих процессов.")
    dates = sorted(set(args.days))
    missing = [name for day in dates for name in (f"book-{day}.zip", f"trades-{day}.csv.gz", f"binance-{day}.zip")
               if not (args.raw / name).is_file()]
    if missing:
        parser.error("Архивы ещё не готовы: " + ", ".join(missing))
    tasks = [(day, args.inputs, args.raw, args.latency_ms) for day in dates]
    results = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for future in as_completed([pool.submit(day_replay, job) for job in tasks]):
            day, rows, diagnostics = future.result()
            print(f"Ноябрь {day}: {len(rows)} сигналов, {diagnostics['book_events']} обновлений стакана, "
                  f"{diagnostics['trade_events']} сделок", flush=True)
            results.append((day, rows, diagnostics))
    report = summarize(sorted(results), args.latency_ms)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".part")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    temporary.replace(args.output)


if __name__ == "__main__":
    main()
