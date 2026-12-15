"""Compare the same price-action detectors on Bybit candles and sampled bid/ask archives."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal, ROUND_FLOOR
from gzip import open as gzip_open
from heapq import merge
import json
from pathlib import Path
from statistics import mean, median

from .capital import CapitalSettings, order_capital
from .engine import Decision, Engine, price
from .market import SYMBOLS
from .price_action import MINUTE, NAMES, PRIORITY, TIMEFRAMES, VERSION, PriceActionStrategy, Rules, risk_settings

DAY = 1440 * MINUTE
STARTING = CapitalSettings()
LOT_STEPS = {"BTCUSDT": Decimal("0.001"), "ETHUSDT": Decimal("0.01")}
BASE_SPREAD_BPS = 1.0
COMPARISONS = ("combined", "legacy", "momentum")
TARGET_TRAILS = ("target-third", "move-third")
DEFAULT_INPUTS = Path(__file__).resolve().parents[1] / "data/strategy-catalog/inputs"


def utc(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000)


def read_json(path):
    with gzip_open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


class History:
    def __init__(self, rows):
        self.bars = {"1": [dict(zip(("time", "open", "high", "low", "close", "volume"), row[:6]), confirmed=True)
                           for row in rows]}
        self.minute = {bar["time"]: bar for bar in self.bars["1"]}
        times = list(self.minute)
        if len(times) != len(rows) or times != sorted(times):
            raise ValueError("Свечи Bybit должны идти по времени без дублирующихся минут")
        for interval in ("5", "15"):
            count = int(interval)
            self.bars[interval] = []
            for i, bar in enumerate(self.bars["1"]):
                first = bar["time"]
                if first % (count * MINUTE):
                    continue
                chunk = self.bars["1"][i:i+count]
                if len(chunk) == count and chunk[-1]["time"] == first + (count - 1) * MINUTE:
                    self.bars[interval].append({"time": first, "open": bar["open"],
                        "high": max(item["high"] for item in chunk), "low": min(item["low"] for item in chunk),
                        "close": chunk[-1]["close"], "volume": sum(item["volume"] for item in chunk), "confirmed": True})
        self.starts = {interval: [bar["time"] for bar in values] for interval, values in self.bars.items()}

    def closed(self, at):
        windows = {}
        for interval, count in TIMEFRAMES.items():
            end = bisect_right(self.starts[interval], at - int(interval) * MINUTE)
            windows[interval] = self.bars[interval][max(0, end - count):end]
        return windows


class PlanningMarket:
    def health(self):
        return {"source": "archive"}


class Portfolio:
    def __init__(self, planner, funding, end, holding_seconds, funding_prices=None, *, trail=None):
        self.planner = planner
        self.funding = funding
        self.end = end
        self.holding_ms = holding_seconds * 1000 if holding_seconds is not None else None
        self.entry_window_ms = PriceActionStrategy.holding_seconds * 1000
        self.funding_prices = funding_prices
        self.trail = trail
        self.risk = planner.risk
        self.counts = Counter()
        self.attempts = set()
        self.position = None
        self.trades = []
        self.equity = self.peak = float(STARTING.balance)
        self.drawdown = 0
        self.last_exit = -DAY
        self.day_pnl = defaultdict(float)
        self.session_pnl = defaultdict(float)
        self.loss_streak = defaultdict(int)

    def try_entry(self, symbol, decision, at, bid, ask):
        context = decision.knowledge_context or {}
        key = symbol, decision.setup_key or f"minute:{at // MINUTE}"
        if key in self.attempts:
            return False
        self.attempts.add(key)
        self.counts["signals"] += 1
        if self.position is not None:
            self.counts["busy"] += 1
            return False
        session = at // (90 * MINUTE)
        deadline = at + self.holding_ms if self.holding_ms is not None else None
        entry_window_end = at + self.entry_window_ms
        if (at - self.last_exit < self.risk.cooldown_seconds * 1000 or entry_window_end >= self.end
                or self.day_pnl[at // DAY] <= -float(self.risk.max_daily_loss)
                or self.session_pnl[session] <= -float(self.risk.max_session_loss)
                or self.loss_streak[session] >= self.risk.max_consecutive_losses
                or self.peak - self.equity >= float(self.risk.max_equity_drawdown)):
            self.counts["risk_filtered"] += 1
            return False
        funding = self.funding[symbol]
        next_funding = bisect_right(funding, at - 1)
        if next_funding < len(funding) and funding[next_funding] <= entry_window_end + 5000:
            self.counts["funding_filtered"] += 1
            return False
        quote = {"bid": bid, "ask": ask}
        side = 1 if decision.action == "LONG" else -1
        try:
            stop = price(decision.stop_loss) if decision.stop_loss is not None else None
            low, high, stop, target = self.planner._plan_levels(decision.action, quote, stop)
            if decision.invalidation_price is not None:
                self.planner._check_setup_boundary(decision.action, price(decision.invalidation_price), quote)
            bid_d, ask_d, mid = self.planner._quote_values(quote)
            entry = (ask_d if side > 0 else bid_d) * (1 + side * self.risk.slippage_rate)
            side_quote = bid_d if side > 0 else ask_d
            if not low <= entry <= high or not side * (side_quote - stop) > 0 or not side * (target - side_quote) > 0:
                raise ValueError("Недопустимые уровни")
            worst = high if side > 0 else low
            unit_risk = side * (worst - stop) + worst * self.planner._quote_cost_rate(bid_d, ask_d, mid)
            capacity = order_capital(high, STARTING.leverage, self.risk.fee_rate, side)
            units = min(Decimal(str(self.equity)) / capacity, self.risk.max_trade_loss / unit_risk,
                        self.risk.quote_notional / high)
            step = LOT_STEPS[symbol]
            units = (units / step).to_integral_value(rounding=ROUND_FLOOR) * step
            if units < step or units * entry < 5:
                raise ValueError("Недостаточный объём")
        except (TypeError, ValueError):
            self.counts["plan_rejected"] += 1
            return False
        self.position = {"symbol": symbol, "action": decision.action, "side": side,
                         "strategy": context.get("scenario", "baseline"), "setup": decision.setup_key,
                         "regime": context.get("regime", "unknown"), "opened_at": at, "deadline": deadline,
                         "stop": float(stop), "initial_stop": float(stop), "target": float(target), "entry": float(entry),
                         "entry_mid": float(mid), "entry_quote": ask if side > 0 else bid,
                         "entry_reason": decision.reason, "quantity": float(units), "mfe_bps": 0., "mae_bps": 0.,
                         "funding_pnl": 0., "funding_events": [],
                         "last_quote": at, "last_bid": bid, "last_ask": ask, "context": context}
        if self.trail is not None:
            self.position.update(trail=self.trail, favourable_move=0., trail_activated_at=None)
        self.counts["filled"] += 1
        return True

    @staticmethod
    def excursion(pos, value):
        observed = pos["side"] * (value / pos["entry"] - 1) * 10_000
        pos["mfe_bps"] = max(pos["mfe_bps"], observed)
        pos["mae_bps"] = max(pos["mae_bps"], -observed)

    def tighten_stop(self, at, quote):
        if self.trail is None:
            return
        pos = self.position
        side, entry = pos["side"], pos["entry"]
        progress = max(pos["favourable_move"], side * (quote - entry))
        pos["favourable_move"] = progress
        target_third = side * (pos["target"] - entry) / 3
        if progress < target_third:
            return
        pullback = target_third if self.trail == "target-third" else progress / 3
        proposed = entry + side * (progress - pullback)
        if side * (proposed - pos["stop"]) > 0:
            if pos["trail_activated_at"] is None:
                pos["trail_activated_at"] = at
                self.counts["trail_activated"] += 1
            pos["stop"] = proposed

    def apply_funding(self, at):
        pos = self.position
        if self.funding_prices is None or pos is None:
            return
        symbol = pos["symbol"]
        schedule = self.funding[symbol]
        after = pos["funding_events"][-1]["at"] if pos["funding_events"] else pos["opened_at"]
        for index in range(bisect_right(schedule, after), bisect_right(schedule, at)):
            event = schedule[index]
            rate, mark = self.funding_prices[symbol][event]
            payment = -pos["side"] * pos["quantity"] * mark * rate
            pos["funding_events"].append({"at": event, "rate": rate, "mark": mark, "pnl_usdt": payment})
            pos["funding_pnl"] += payment
            self.day_pnl[event // DAY] += payment

    def valuation(self, exit_side):
        pos = self.position
        entry, side, quantity = pos["entry"], pos["side"], pos["quantity"]
        exit_price = exit_side * (1 - side * float(self.risk.slippage_rate))
        fees = (entry + exit_price) * quantity * float(self.risk.fee_rate)
        net = side * (exit_price - entry) * quantity - fees + pos["funding_pnl"]
        return exit_price, fees, net

    def close(self, at, exit_side, exit_mid, reason):
        pos = self.position
        self.excursion(pos, exit_side)
        entry, side, quantity = pos["entry"], pos["side"], pos["quantity"]
        exit_price, fees, net = self.valuation(exit_side)
        gross = side * (exit_mid - pos["entry_mid"]) * quantity
        spread = (abs(pos["entry_quote"] - pos["entry_mid"]) + abs(exit_side - exit_mid)) * quantity
        slip = (abs(entry - pos["entry_quote"]) + abs(exit_price - exit_side)) * quantity
        self.trades.append({**pos, "closed_at": at, "reason": reason, "exit_price": exit_price,
                            "fees": fees, "spread_cost": spread, "slippage_cost": slip, "gross": gross, "net": net})
        self.equity += net
        self.peak = max(self.peak, self.equity)
        self.drawdown = max(self.drawdown, self.peak - self.equity)
        self.day_pnl[at // DAY] += net - pos["funding_pnl"]
        slot = pos["opened_at"] // (90 * MINUTE)
        self.session_pnl[slot] += net
        self.loss_streak[slot] = self.loss_streak[slot]+1 if net < 0 else 0
        self.last_exit, self.position = at, None

    def bar(self, at, candle, spread_bps):
        pos = self.position
        if pos is None:
            return
        if candle is None:
            self.counts["coverage_gap"] += 1
            self.position = None
            return
        self.apply_funding(at)
        side = pos["side"]
        multiplier = 1 - side * spread_bps / 20_000
        favourable, adverse = ("high", "low") if side > 0 else ("low", "high")
        worst, best = candle[adverse] * multiplier, candle[favourable] * multiplier
        if side*(worst-pos["stop"]) <= 0:
            opening = candle["open"] * multiplier
            exit_side = min(opening, pos["stop"]) if side > 0 else max(opening, pos["stop"])
            reason = "TRAIL" if pos.get("trail_activated_at") is not None else "SL"
            self.close(at+MINUTE, exit_side, exit_side/multiplier, reason)
        elif side*(best-pos["target"]) >= 0:
            self.close(at+MINUTE, pos["target"], pos["target"]/multiplier, "TP")
        else:
            for value in (worst, best):
                self.excursion(pos, value)
            close_at = at + MINUTE
            mid = candle["close"]
            half_spread = mid * spread_bps / 20_000
            pos.update(last_quote=close_at, last_bid=mid-half_spread, last_ask=mid+half_spread)
            if pos["deadline"] is not None and close_at >= pos["deadline"]:
                self.close(close_at, mid*multiplier, mid, "TIME")
            else:
                # The high/low of this bar can tighten the stop only for the next bar.
                self.tighten_stop(close_at, best)

    def tick(self, symbol, at, bid, ask):
        pos = self.position
        if pos is None or pos["symbol"] != symbol:
            return
        deadline = pos["deadline"]
        if deadline is not None and at > deadline and deadline - pos["last_quote"] <= 5000:
            final_bid, final_ask = pos["last_bid"], pos["last_ask"]
            self.close(deadline, final_bid if pos["side"] > 0 else final_ask,
                       (final_bid+final_ask)/2, "TIME")
            return
        if at-pos["last_quote"] > 10_000 or (deadline is not None and at > deadline):
            self.counts["coverage_gap"] += 1
            self.position = None
            return
        self.apply_funding(at)
        pos.update(last_quote=at, last_bid=bid, last_ask=ask)
        side = pos["side"]
        observed = bid if side > 0 else ask
        self.excursion(pos, observed)
        if deadline is not None and at >= deadline:
            self.close(at, observed, (bid+ask)/2, "TIME")
        elif side*(observed-pos["stop"]) <= 0:
            self.close(at, observed, (bid+ask)/2, "TRAIL" if pos.get("trail_activated_at") is not None else "SL")
        elif side*(observed-pos["target"]) >= 0:
            self.close(at, observed, (bid+ask)/2, "TP")
        else:
            self.tighten_stop(at, observed)

    def open_mark(self):
        pos = self.position
        if pos is None:
            return None
        estimate = None
        if 0 <= self.end - pos["last_quote"] <= 10_000:
            exit_side = pos["last_bid"] if pos["side"] > 0 else pos["last_ask"]
            estimate = round(self.valuation(exit_side)[2], 4)
        return {**pos, "holding_seconds": (self.end-pos["opened_at"])/1000, "estimated_net_usdt": estimate}

    def summary(self):
        trades = self.trades
        values = [item["net"] for item in trades]
        durations = [(trade["closed_at"] - trade["opened_at"]) / 1000 for trade in trades]
        wins = [value for value in values if value > 0]
        losses = [value for value in values if value < 0]
        by_regime = {}
        for regime in sorted({item["regime"] for item in trades}):
            sample = [row["net"] for row in trades if row["regime"] == regime]
            by_regime[regime] = {"n": len(sample), "net_usdt": round(sum(sample), 4)}
        opened = self.open_mark()
        mark = opened["estimated_net_usdt"] if opened is not None else 0
        return {"counts": dict(self.counts), "closed": len(trades), "wins": len(wins),
                "win_rate": len(wins)/len(trades) if trades else None,
                "fill_rate": self.counts["filled"]/self.counts["signals"] if self.counts["signals"] else None,
                "net_usdt": round(sum(values), 4), "gross_usdt": round(sum(t["gross"] for t in trades), 4),
                "fees_usdt": round(sum(t["fees"] for t in trades), 4), "drawdown_usdt": round(self.drawdown, 4),
                "funding_pnl_usdt": round(sum(t["funding_pnl"] for t in trades), 4),
                "open_at_end": bool(opened), "open_estimated_usdt": mark if opened else None,
                "net_with_open_mark_usdt": round(sum(values) + mark, 4) if mark is not None else None,
                "spread_cost_usdt": round(sum(t["spread_cost"] for t in trades), 4),
                "slippage_cost_usdt": round(sum(t["slippage_cost"] for t in trades), 4),
                "mean_win_usdt": mean(wins) if wins else None, "mean_loss_usdt": mean(losses) if losses else None,
                "expectancy_usdt": mean(values) if values else None,
                "profit_factor": sum(wins)/-sum(losses) if losses else None,
                "mean_mfe_bps": mean(t["mfe_bps"] for t in trades) if trades else None,
                "mean_mae_bps": mean(t["mae_bps"] for t in trades) if trades else None,
                "median_holding_seconds": median(durations) if durations else None,
                "max_holding_seconds": max(durations, default=None),
                "exits": dict(Counter(t["reason"] for t in trades)), "regimes": by_regime}


class Study:
    def __init__(self, history, funding, start, end, *, rules=None, spread=BASE_SPREAD_BPS, target=3,
                 price_action_only=False, no_time_exit=False, funding_prices=None, trail_to_target=False):
        self.history, self.start, self.end = history, start, end
        self.spread = spread
        self.strategy = PriceActionStrategy(rules)
        self.legacy = None
        if not price_action_only:
            from .strategy import PythonStrategy

            self.legacy = PythonStrategy()
        self.planner = Engine(PlanningMarket(), ":memory:", risk=replace(risk_settings(), min_net_reward_risk=target))
        plans = tuple(NAMES) if price_action_only else (*NAMES, *COMPARISONS)
        horizon = None if no_time_exit else self.strategy.holding_seconds
        self.portfolios = {}
        self.entries = {}
        for name in plans:
            self.entries[name] = []
            for trail in TARGET_TRAILS if trail_to_target else (None,):
                portfolio = Portfolio(self.planner, funding, end, horizon, funding_prices, trail=trail)
                self.entries[name].append(portfolio)
                self.portfolios[f"{name}:{trail}" if trail else name] = portfolio
        self.last_minute = {}
        self.cached = {}
        self.observations = Counter()
        self.actionable_minutes = set()

    def check(self, symbol, at, bid, ask):
        minute = at // MINUTE
        if self.last_minute.get(symbol) != minute:
            self.last_minute[symbol] = minute
            windows = self.history[symbol].closed(at)
            setups, _ = self.strategy.scan(symbol, windows, at)
            self.observations["symbol_minutes"] += 1
            self.observations["no_setup_minutes"] += not bool(setups)
            legacy, impulse = None, 0
            if self.legacy is not None:
                legacy, _ = self.legacy.classify(windows["5"][-self.legacy.window_size:], at)
                m1 = windows["1"]
                impulse = m1[-1]["close"]/m1[-6]["close"] - 1 if len(m1) >= 6 else 0
            self.cached[symbol] = setups, legacy, impulse
        setups, old_setup, impulse = self.cached[symbol]
        snapshot = {"bid": bid, "ask": ask, "fresh": True, "snapshot_at_ms": at, "source": "archive"}
        eligible = defaultdict(list)
        for setup in setups:
            if (decision := self.strategy.consider(setup, snapshot)) is not None:
                eligible[setup.strategy].append((setup, decision))
        for strategy_id, matches in eligible.items():
            if len({item[0].side for item in matches}) == 1:
                decision = max(matches, key=lambda item: item[0].event_at)[1]
                for portfolio in self.entries[strategy_id]:
                    portfolio.try_entry(symbol, decision, at, bid, ask)
        unambiguous = len({setup.side for entries in eligible.values() for setup, _ in entries}) == 1
        if unambiguous:
            self.actionable_minutes.add((symbol, minute))
        if self.legacy is None:
            return
        if unambiguous:
            selected = next(strategy for strategy in PRIORITY if strategy in eligible)
            decision = max(eligible[selected], key=lambda item: item[0].event_at)[1]
            self.portfolios["combined"].try_entry(symbol, decision, at, bid, ask)
        if old_setup and (decision := self.legacy.confirm(old_setup, snapshot)).action != "WAIT":
            self.portfolios["legacy"].try_entry(symbol, decision, at, bid, ask)
        if abs(impulse) >= .0012:
            self.portfolios["momentum"].try_entry(symbol, Decision("LONG" if impulse > 0 else "SHORT", "Импульс M5"),
                                                 at, bid, ask)

    def minutes(self):
        for at in range(self.start, self.end, MINUTE):
            candles = {symbol: self.history[symbol].minute.get(at) for symbol in SYMBOLS}
            for symbol, bar in candles.items():
                if bar:
                    middle = bar["open"]
                    self.check(symbol, at, middle*(1-self.spread/20_000), middle*(1+self.spread/20_000))
            for portfolio in self.portfolios.values():
                if portfolio.position:
                    portfolio.bar(at, candles[portfolio.position["symbol"]], self.spread)
        return self.result()

    def ticks(self, tapes):
        def events(symbol):
            for at, bid, ask, *_ in tapes[symbol]:
                if self.start <= at < self.end:
                    yield at, symbol, bid, ask
        for at, symbol, bid, ask in merge(*(events(symbol) for symbol in SYMBOLS)):
            for portfolio in self.portfolios.values():
                portfolio.tick(symbol, at, bid, ask)
            self.check(symbol, at, bid, ask)
        return self.result()

    def result(self):
        self.planner.close()
        for portfolio in self.portfolios.values():
            if portfolio.position is not None and portfolio.holding_ms is not None:
                portfolio.counts["coverage_gap"] += 1
        self.observations["actionable_symbol_minutes"] = len(self.actionable_minutes)
        self.observations["wait_symbol_minutes"] = self.observations["symbol_minutes"] - len(self.actionable_minutes)
        return {"coverage": dict(self.observations),
                "summaries": {name: portfolio.summary() for name, portfolio in self.portfolios.items()},
                "open_positions": {name: portfolio.open_mark() for name, portfolio in self.portfolios.items()
                                   if portfolio.position is not None},
                "trades": {name: portfolio.trades for name, portfolio in self.portfolios.items()}}


def run(inputs, quick=False, *, price_action_only=False, no_time_exit=False, trail_to_target=False):
    no_time_exit = no_time_exit or trail_to_target
    price_action_only = price_action_only or no_time_exit
    history = {symbol: History(read_json(inputs / f"{symbol}-linear-1.json.gz")) for symbol in SYMBOLS}
    rates = {symbol: read_json(inputs / f"{symbol}-funding.json.gz") for symbol in SYMBOLS}
    funding = {symbol: [item[0] for item in rows] for symbol, rows in rates.items()}
    funding_prices = None
    if no_time_exit:
        funding_prices = {}
        for symbol, rows in rates.items():
            marks = {row[0]: row[1] for row in read_json(inputs / f"{symbol}-mark-60.json.gz")}
            if any(at not in marks for at, _ in rows):
                raise ValueError(f"Архив {symbol} не содержит цену маркировки на каждый момент фандинга")
            funding_prices[symbol] = {at: (rate, marks[at]) for at, rate in rows}
    periods = {"development": ("2026-09-22", "2026-10-13"), "validation": ("2026-10-13", "2026-11-03"),
               "holdout": ("2026-11-03", "2026-11-24")}
    funding_method = ("Фактические ставки и открытие свечи mark price на момент фандинга. "
                      "Первоначальный фильтр входа за 5 минут до фандинга сохранён. "
                      "Открытые позиции оценены на конец периода отдельно, без закрытия."
                      if no_time_exit else "Входы через событие фандинга исключаются.")
    exit_mode = "trailing-stop-or-target" if trail_to_target else "stop-or-target" if no_time_exit else "stop-target-or-time"
    result = {"version": VERSION, "mode": "price-action-only" if price_action_only else "comparison",
              "exit_mode": exit_mode,
              "rules": asdict(Rules()), "holding_seconds": None if no_time_exit else PriceActionStrategy.holding_seconds,
              "with_reference_cards": not price_action_only,
              "balance": float(STARTING.balance), "leverage": STARTING.leverage,
              "risk": {key: str(value) for key, value in asdict(risk_settings()).items()},
              "spread_bps_on_m1": BASE_SPREAD_BPS, "lot_step_assumptions": {key: str(value) for key, value in LOT_STEPS.items()},
              "execution": "Вход по открытию следующей минуты или зафиксированному bid/ask; FVG требует исполнимой цены у средней линии. "
                           "Стоп раньше цели при двойном касании M1. Нет модели очереди/частичного исполнения.",
              "funding_method": funding_method,
              "periods": {}, "depth_samples": {}, "sensitivity": {}}
    if trail_to_target:
        result["trailing_stop"] = {
            "activation": "Одна треть расстояния от входа до исходной цели по исполнимой котировке.",
            "target-third": "Отступ равен одной трети исходного расстояния от входа до цели.",
            "move-third": "Отступ равен одной трети роста от входа до лучшей цены в сторону сделки.",
            "execution": "Стоп только подтягивается. Исходная цель сохраняется. На свечах обновление вступает в силу после закрытия свечи.",
        }
    for name, (start, end) in periods.items():
        left, right = utc(start), utc(end)
        if quick:
            right = min(right, left+DAY)
        result["periods"][name] = {"from": left, "to_exclusive": right,
                                   **Study(history, funding, left, right, price_action_only=price_action_only,
                                           no_time_exit=no_time_exit, funding_prices=funding_prices,
                                           trail_to_target=trail_to_target).minutes()}
        print(f"Завершён период {name}", flush=True)
    if not quick:
        left, right = utc("2026-10-27"), utc("2026-11-03")
        if not price_action_only:
            for name, rules, spread, target in (("reference", Rules(), BASE_SPREAD_BPS, 3),
                                               ("ny-window", Rules(ny_only=True), BASE_SPREAD_BPS, 3),
                                               ("swings-2", Rules(pivot_radius=2), BASE_SPREAD_BPS, 3),
                                               ("spread-2bps", Rules(), 2.0, 3), ("target-4r", Rules(), BASE_SPREAD_BPS, 4)):
                result["sensitivity"][name] = {"from": left, "to_exclusive": right, "spread_bps": spread,
                                                 "target": target,
                                                 **Study(history, funding, left, right, rules=rules, spread=spread,
                                                         target=target).minutes()}
        for day in (20, 23):
            left = utc(f"2026-11-{day:02d}")
            tapes = {symbol: read_json(inputs / f"{symbol}-depth-{day}.json.gz")["quotes"] for symbol in SYMBOLS}
            result["depth_samples"][str(day)] = {"from": left, "to_exclusive": left+DAY,
                                                  **Study(history, funding, left, left+DAY,
                                                          price_action_only=price_action_only, no_time_exit=no_time_exit,
                                                          funding_prices=funding_prices,
                                                          trail_to_target=trail_to_target).ticks(tapes)}
            print(f"Завершена проверка стакана {day} ноября", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--price-action-only", action="store_true",
                        help="Проверить S01–S07 отдельно, без объединения сценариев и загрузки карточек.")
    parser.add_argument("--no-time-exit", action="store_true",
                        help="Проверить S01–S07 с выходом только по стопу или цели, учитывая фандинг.")
    parser.add_argument("--trail-to-target", action="store_true",
                        help="Проверить фиксированный и пропорциональный отступ, с постоянной целью и без таймера.")
    args = parser.parse_args()
    report = run(args.inputs, args.quick, price_action_only=args.price_action_only,
                 no_time_exit=args.no_time_exit, trail_to_target=args.trail_to_target)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
