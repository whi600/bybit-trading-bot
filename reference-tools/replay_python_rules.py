"""Reproducible chronological replay of the application rules against archived Bybit BBO."""

from argparse import ArgumentParser
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
import gzip
from heapq import merge
import json
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from terminal.engine import Decision, Engine, MAX_QUOTE_AGE_MS, RiskSettings, SYMBOLS, price
from terminal.strategy import PythonStrategy

DATA = PROJECT / "data" / "model"
ARCHIVES = (DATA / "timed-signals-2026-11-23" / "market", DATA / "event-strategy-lab-2026-11-21")
STEP = 300_000


def timestamp(day):
    return (day - date(1970, 1, 1)).days * 86_400_000


def candles(symbol):
    minute = {}
    for root in reversed(ARCHIVES):
        for row in json.loads((root / f"{symbol}-klines.json").read_text()):
            minute[row[0]] = row
    result = {}
    for start in sorted(minute):
        if start % STEP:
            continue
        bars = [minute.get(t) for t in range(start, start + STEP, 60_000)]
        if not all(bars):
            continue
        result[start] = {"time": start, "open": bars[0][1], "high": max(b[2] for b in bars),
                         "low": min(b[3] for b in bars), "close": bars[-1][4],
                         "volume": sum(b[5] for b in bars), "confirmed": True}
    return result


def quotes(symbol, start, end):
    day = start
    while day < end:
        name = f"{day}_{symbol}-bbo.json.gz"
        archive = next((root / name for root in ARCHIVES if (root / name).is_file()), None)
        if archive is None:
            raise FileNotFoundError(name)
        with gzip.open(archive, "rt") as stream:
            data = json.load(stream)
        for ts, bid, ask, *_ in data["samples"]:
            if timestamp(day) < ts <= timestamp(day + timedelta(days=1)) and bid < ask:
                yield ts, symbol, bid, ask
        day += timedelta(days=1)


class Tape:
    def health(self):
        return {"source": "historical"}


class Lane:
    def __init__(self, rule, risk):
        self.rule = rule
        self.engine = Engine(Tape(), ":memory:", risk=risk)
        self.pending = None
        self.position = None
        self.closed = []
        self.counts = Counter()
        self.attempts = set()
        self.rejected = set()

    def observe(self, at, symbol, bid, ask, candle_end, setup, impulse):
        if self.position:
            current = self.position
            if current["symbol"] != symbol:
                return
            side = bid if current["direction"] > 0 else ask
            current["gap"] |= at - current["last_quote_at"] > MAX_QUOTE_AGE_MS
            current["last_quote_at"] = at
            current["last_quote"] = (bid, ask)
            direction = current["direction"]
            stop = direction * (side - current["stop"]) <= 0
            target = direction * (side - current["target"]) >= 0
            if not (stop or target):
                return
            quote = {"bid": bid, "ask": ask}
            amounts = self.engine._exit_amounts(current, quote)
            self.closed.append({"symbol": symbol, "setup": current["setup"],
                                "entry_at": current["entry_at"], "exit_at": at,
                                "exit": "SL" if stop else "TP", "gap": current["gap"],
                                "net": float(amounts["pnl_net"])})
            self.position = None
            return

        if self.pending:
            requested, wanted, plan, stop, levels, original, key = self.pending
            if wanted != symbol or requested == at:
                return
            self.pending = None
            if at - requested > MAX_QUOTE_AGE_MS or candle_end != key[1]:
                self.counts["entry_quote_missing"] += 1
                return
            quote = {"bid": bid, "ask": ask}
            try:
                self.engine._check_entry_drift(original, quote)
                if plan.invalidation_price is not None:
                    self.engine._check_setup_boundary(plan.action, price(plan.invalidation_price), quote)
                try:
                    entry, _, _ = self.engine._validate_levels(plan.action, *levels, quote)
                except ValueError:
                    levels = self.engine._plan_levels(plan.action, quote, stop)
                    entry, _, _ = self.engine._validate_levels(plan.action, *levels, quote)
            except ValueError:
                self.counts["fill_rejected"] += 1
                return
            risk = self.engine.risk
            direction = 1 if plan.action == "LONG" else -1
            self.position = {"symbol": symbol, "action": plan.action, "direction": direction,
                             "setup": key[2], "entry_at": at, "entry_price": entry,
                             "stop": float(levels[2]), "target": float(levels[3]),
                             "quantity": risk.quote_notional / entry, "fees": risk.quote_notional * risk.fee_rate,
                             "entry_mid": (price(bid) + price(ask)) / 2, "fee_rate": risk.fee_rate,
                             "slippage_rate": risk.slippage_rate, "spread_cost": Decimal(0),
                             "slippage_cost": Decimal(0), "gap": False, "last_quote_at": at,
                             "last_quote": (bid, ask)}
            self.counts["entered"] += 1
            return

        if self.rule == "momentum_15m":
            if not impulse:
                return
            action = "LONG" if impulse > 0 else "SHORT"
            plan = Decision(action, "Изменение цены по закрытым свечам за 15 минут")
            kind = self.rule
        else:
            if setup is None or self.rule not in ("both", setup.kind):
                return
            plan = STRATEGY.confirm(setup, {"fresh": True, "bid": bid, "ask": ask})
            if plan.action == "WAIT":
                return
            kind = setup.kind
        key = symbol, candle_end, kind
        if key in self.attempts:
            return
        quote = {"bid": bid, "ask": ask}
        stop = price(plan.stop_loss) if plan.stop_loss is not None else None
        try:
            levels = self.engine._plan_levels(plan.action, quote, stop)
            self.engine._validate_levels(plan.action, *levels, quote)
        except ValueError:
            if key not in self.rejected:
                self.rejected.add(key)
                self.counts["signal_rejected"] += 1
            return
        self.attempts.add(key)
        self.counts["qualified"] += 1
        self.pending = at, symbol, plan, stop, levels, quote, key

    def summary(self, end_at):
        usable = [row["net"] for row in self.closed if not row["gap"]]
        pnl = peak = drawdown = 0.0
        for net in usable:
            pnl += net
            peak = max(pnl, peak)
            drawdown = max(drawdown, peak - pnl)
        open_mark = None
        if self.position and not self.position["gap"] and end_at - self.position["last_quote_at"] <= MAX_QUOTE_AGE_MS:
            bid, ask = self.position["last_quote"]
            open_mark = round(float(self.engine._exit_amounts(self.position, {"bid": bid, "ask": ask})["pnl_net"]), 4)
        return {**self.counts, "closed": len(usable), "wins": sum(net > 0 for net in usable),
                "net_usdt": round(pnl, 4), "drawdown_usdt": round(drawdown, 4),
                "gapped": len(self.closed) - len(usable), "open_at_end": bool(self.position),
                "open_mark_usdt": open_mark,
                "exits": dict(Counter(row["exit"] for row in self.closed if not row["gap"]))}


STRATEGY = PythonStrategy()


def run(start, end):
    bars = {symbol: candles(symbol) for symbol in SYMBOLS}
    cached = {}
    lanes = {(rule, slip): Lane(rule, RiskSettings(slippage_bps=Decimal(slip)))
             for rule in ("both", "breakout", "failed_breakout", "momentum_15m") for slip in (1, 2)}
    observed = Counter()
    for at, symbol, bid, ask in merge(*(quotes(symbol, start, end) for symbol in SYMBOLS)):
        if at >= timestamp(end):
            break
        observed[symbol] += 1
        boundary = at // STEP * STEP
        data = cached.get(symbol)
        if not data or data[0] != boundary:
            window = [bars[symbol].get(t) for t in range(boundary - STRATEGY.window_size * STEP, boundary, STEP)]
            setup = impulse = None
            if all(window):
                setup, _ = STRATEGY.classify(window, at)
                impulse = window[-1]["close"] / window[-4]["close"] - 1
            data = cached[symbol] = boundary, setup, impulse
        for lane in lanes.values():
            lane.observe(at, symbol, bid, ask, *data)
    results = {}
    for (rule, slip), lane in lanes.items():
        results[f"{rule}/{slip}bps"] = {**lane.summary(timestamp(end)), "trades": lane.closed}
        lane.engine.close()
    return {"from_utc": str(start), "until_utc": str(end), "bbo_samples": dict(observed), "results": results}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PROJECT / "data" / "python-rules" / "historical.json")
    args = parser.parse_args()
    report = {"rules": STRATEGY.knowledge_version,
              "assumptions": {"notional_usdt": 1000, "fee_bps_per_side": 5.5, "funding": False,
                              "max_active_positions_per_lane": 1, "exit": "stop or target, no time limit",
                              "entry": "next 2s archive quote after signal, only if revalidated",
                              "market_order_size_and_account_limits_simulated": False,
                              "periods_reused_for_other_prior_studies": True},
              "periods": []}
    for start, end in (("2026-11-14", "2026-11-21"), ("2026-11-21", "2026-11-23")):
        segment = run(date.fromisoformat(start), date.fromisoformat(end))
        report["periods"].append(segment)
        print(start, end, {key: {k: v for k, v in row.items() if k != "trades"}
                           for key, row in segment["results"].items()}, flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
