"""Replay the BTC/ETH pair with net take-profit as its only exit signal."""

from dataclasses import dataclass
import json
from statistics import median

from replay_catalog import FEE, HALF_SPREAD, NOTIONAL, ROOT, load
from replay_pairs_41 import ENTRY_Z, HOUR, MINUTE, SYMBOLS, WINDOWS, PairsReplay, spread_score, timestamp

TARGETS = (0.01, 0.5, 1, 3, 5, 10)
PERIODS = ("continuous", "selection", "new_holdout", "old_early", "old_late")


@dataclass
class Trade:
    entered: int
    btc_entry: float
    eth_entry: float
    btc_qty: float
    eth_qty: float
    side: int
    beta: float
    min_liquidation: float
    triggered: int | None = None
    trigger_net: float | None = None

    @classmethod
    def enter(cls, at, btc, eth, side, beta, friction):
        btc_entry = btc * (1 + side * friction)
        eth_entry = eth * (1 - side * friction)
        stake = NOTIONAL / (1 + beta)
        return cls(at, btc_entry, eth_entry, stake / btc_entry, stake * beta / eth_entry, side, beta, 0.0)

    def net_if_closed(self, at, btc, eth, friction, funding):
        side = self.side
        btc_exit = btc * (1 - side * friction)
        eth_exit = eth * (1 + side * friction)
        btc_net = self.btc_qty * (side * (btc_exit - self.btc_entry) - FEE * (self.btc_entry + btc_exit))
        eth_net = self.eth_qty * (-side * (eth_exit - self.eth_entry) - FEE * (self.eth_entry + eth_exit))
        return (btc_net + eth_net
                - funding[0].paid(self.entered, at, self.btc_qty, side)
                - funding[1].paid(self.entered, at, self.eth_qty, -side))

    def outcome(self, at, net, reason):
        return {"entered": self.entered, "at": at, "reason": reason, "net": net, "beta": self.beta,
                "btc_side": self.side, "hours": (at - self.entered) / HOUR,
                "min_liquidation": self.min_liquidation, "triggered": self.triggered, "trigger_net": self.trigger_net}


class ProfitReplay:
    def __init__(self):
        base = PairsReplay()
        self.funding = base.funding
        self.signals = {}
        for index, (btc, eth, beta) in base.history.items():
            if beta is None or not 0.2 <= beta <= 4:
                continue
            z, _ = spread_score(btc, eth, base.log_closes[index - 1], beta)
            if z is not None and abs(z) >= ENTRY_Z:
                self.signals[base.bars[index][0]] = (-1 if z > 0 else 1, beta)

        series = []
        start = timestamp("2026-07-01")
        end = timestamp("2026-11-24")
        for symbol in SYMBOLS:
            rows = load(f"pairs41-jul-sep-{symbol}-linear-1")
            rows.extend(load(f"{symbol}-linear-1"))
            if len(rows) != (end - start) // MINUTE or any(row[0] != start + i * MINUTE for i, row in enumerate(rows)):
                raise ValueError(f"Expected uninterrupted minute bars for {symbol}")
            series.append([(row[1], row[4]) for row in rows])
        self.bars = list(zip(*series))
        self.start, self.end = start, end

    def run(self, start, end, target, slip, *, delay=False):
        if not self.start <= start < end <= self.end:
            raise ValueError("Requested period lies outside minute history")
        friction = HALF_SPREAD + slip / 10_000
        trades = []
        position = None
        realized = peak = drawdown = 0.0
        open_hours = None
        first, last = ((at - self.start) // MINUTE for at in (start, end))
        for index in range(first, last):
            at = self.start + index * MINUTE
            ((btc, _), (eth, _)) = self.bars[index]
            if position is None:
                signal = self.signals.get(at)
                if signal is None:
                    continue
                position = Trade.enter(at, btc, eth, *signal, friction)
            net = position.net_if_closed(at, btc, eth, friction, self.funding)
            position.min_liquidation = min(position.min_liquidation, net)
            equity = realized + net
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            if position.triggered is not None or (at > position.entered and net >= target):
                if position.triggered is None:
                    position.triggered, position.trigger_net = at, net
                    if delay:
                        continue
                trades.append(position.outcome(at, net, "profit_trigger"))
                realized += net
                position = None

        unrealized = 0.0
        if position:
            ((_, btc), (_, eth)) = self.bars[last - 1]
            unrealized = position.net_if_closed(end, btc, eth, friction, self.funding)
            position.min_liquidation = min(position.min_liquidation, unrealized)
            equity = realized + unrealized
            drawdown = max(drawdown, peak - equity)
            trades.append(position.outcome(end, unrealized, "open_at_end"))
            open_hours = (end - position.entered) / HOUR
        closed = [trade for trade in trades if trade["reason"] == "profit_trigger"]
        durations = [trade["hours"] for trade in closed]
        return {
            "closed": len(closed), "wins": sum(trade["net"] > 0 for trade in closed),
            "below_target": sum(trade["net"] < target for trade in closed), "realized": realized,
            "open_count": int(position is not None), "open_pnl": unrealized,
            "marked_total": realized + unrealized, "open_hours": open_hours,
            "max_drawdown": drawdown, "worst_floating": min((trade["min_liquidation"] for trade in trades), default=0),
            "median_closed_hours": median(durations) if durations else None,
            "longest_closed_hours": max(durations, default=None),
            "market_time_share": sum(trade["hours"] for trade in trades) / ((end - start) / HOUR),
            "trades": trades,
        }


def main():
    replay = ProfitReplay()
    results = {}
    for window in PERIODS:
        start, end = map(timestamp, WINDOWS[window])
        results[window] = {}
        for target in TARGETS:
            results[window][str(target)] = {
                name: replay.run(start, end, target, slip, delay=delayed)
                for name, slip, delayed in (("base", 1, False), ("stress", 2, False), ("delay_1m", 1, True))
            }
        print(f"Completed {window}", flush=True)
    output = ROOT / "pairs-41-profit.json"
    output.write_text(json.dumps({"windows": {key: WINDOWS[key] for key in PERIODS}, "results": results},
                                 ensure_ascii=False, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
