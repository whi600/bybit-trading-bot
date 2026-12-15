"""Fifteen-minute BTC/ETH paper strategies and executable PnL."""

from collections import Counter, deque
from dataclasses import dataclass, field
from decimal import Decimal
from math import log, log1p, sqrt
from statistics import mean

from .capital import (CapitalSettings, bankruptcy_price, decimal, floor_quantity, liquidation_level,
                      order_capital, shared_step)
from .market import MINUTE_MS

HORIZON = 15 * MINUTE_MS
EXIT_BUFFER = 1_500
BOOK_AGE = 3_000
BOOK_SKEW = 1_500
SLIPPAGE = 0.0001
LINEAR_FEE = 0.00055
SPOT_FEE = 0.001
SETTLEMENT_RESERVE = 0.0005
GROSS_COST_MULTIPLE = 3
TRAILING_COST_MULTIPLE = 2.5
TRAILING_PEAK_FRACTION = 2 / 3
FIRST_NET_POLICY = "strictly_positive_net_or_15m"
COST_POLICY = "gross_three_times_costs"
TRAILING_POLICY = "trailing-third"
PULLBACK_BRACKET_POLICY = "ema-structural-bracket"
LOSS_COST_MULTIPLE = 1.5
ADVERSE_COST_FRACTION = 0.25
RECOVERY_COST_FRACTION = 0.10
RECOVERY_LOOKBACK = 15_000
RECOVERY_LIMIT = 2 * MINUTE_MS
BTC = ("linear", "BTCUSDT")
ETH = ("linear", "ETHUSDT")
SPOT_BTC = ("spot", "BTCUSDT")
PAIR_LOOKBACK = 180
STEP = 5 * MINUTE_MS


@dataclass(frozen=True)
class Book:
    at: int
    bids: tuple
    asks: tuple

    @property
    def midpoint(self):
        return (self.bids[0][0] + self.asks[0][0]) / 2

    def price(self, side, quantity):
        remaining, value = quantity, 0.0
        for price, available in (self.asks if side > 0 else self.bids):
            amount = min(remaining, available)
            value += price * amount
            remaining -= amount
            if remaining <= quantity * 1e-12:
                return value / quantity * (1 + side * SLIPPAGE)
        return None


def usable(books, keys, now):
    selected = [books.get(key) for key in keys]
    if any(not book or not (-1_000 <= now - book.at <= BOOK_AGE) for book in selected):
        return False
    times = [book.at for book in selected]
    return max(times) - min(times) <= BOOK_SKEW


@dataclass(frozen=True)
class Leg:
    key: tuple
    side: int
    quantity: float
    entry: float
    fee: float
    allocated: float = 0.0
    margin: float = 0.0
    leverage: int = 1
    liquidation: float | None = None

    def pnl(self, exit_price):
        return self.quantity * (self.side * (exit_price - self.entry) - self.fee * (self.entry + exit_price))


@dataclass(frozen=True)
class Sizing:
    balance: Decimal
    leverage: int
    lots: dict

    def position(self, books, requests, *, same_quantity=False):
        # Each request gives the intended share of the notional. Cash and carry instead needs equal base quantities.
        if self.balance <= 0 or any(key not in self.lots for key, _, _ in requests):
            return None
        prices = [decimal((books[key].asks if side > 0 else books[key].bids)[0][0] * (1 + side * SLIPPAGE))
                  for key, side, _ in requests]
        lots = [self.lots[key] for key, _, _ in requests]
        ratios = [Decimal(1) if same_quantity else decimal(weight) / ref
                  for (_, _, weight), ref in zip(requests, prices)]
        costs = [order_capital(ref, self.leverage, decimal(SPOT_FEE if key[0] == "spot" else LINEAR_FEE),
                               side, spot=key[0] == "spot") for (key, side, _), ref in zip(requests, prices)]
        factor = self.balance / sum(ratio * cost for ratio, cost in zip(ratios, costs))
        quantities = [lot.bound(factor * ratio, ref, self.leverage) for lot, ratio, ref in zip(lots, ratios, prices)]
        if same_quantity:
            quantities = [floor_quantity(min(quantities), shared_step(lots[0].step, lots[1].step))] * 2
        elif len(requests) == 2:
            anchor = max(range(2), key=lambda i: lots[i].step / ratios[i])
            other = 1 - anchor
            leftover = (self.balance - quantities[anchor] * costs[anchor]) / costs[other]
            desired = quantities[anchor] / ratios[anchor] * ratios[other]
            quantities[other] = lots[other].bound(min(leftover, desired + lots[other].step / 2),
                                                  prices[other], self.leverage)

        legs = []
        used = Decimal(0)
        for (key, side, _), lot, qty in zip(requests, lots, quantities):
            if qty <= 0:
                return None
            execution = books[key].price(side, float(qty))
            if execution is None:
                return None
            entry = decimal(execution)
            spot = key[0] == "spot"
            leverage = 1 if spot else self.leverage
            fee = decimal(SPOT_FEE if spot else LINEAR_FEE)
            notional = qty * entry
            try:
                lot.validate(qty, entry, leverage)
            except ValueError:
                return None
            reserved = order_capital(notional, leverage, fee, side, spot=spot)
            liquidation = liquidation_level(entry, qty, leverage, side, lot)
            used += reserved
            legs.append(Leg(key, side, float(qty), execution, float(fee), float(reserved),
                            float(notional / leverage), leverage, float(liquidation) if liquidation else None))
        return tuple(legs) if used <= self.balance else None


def exit_prices(legs, books, now):
    if not usable(books, [leg.key for leg in legs], now):
        return None
    prices = tuple(books[leg.key].price(-leg.side, leg.quantity) for leg in legs)
    return prices if None not in prices else None


@dataclass(frozen=True)
class Expiry:
    symbol: str
    at: int

    @property
    def key(self):
        return "linear", self.symbol


@dataclass(frozen=True)
class ExitPlan:
    cost: float
    entry_mids: tuple
    invalidation: float | None = None
    policy: str = COST_POLICY
    structural_loss: float | None = None

    @property
    def gross_multiple(self):
        return TRAILING_COST_MULTIPLE if self.policy == TRAILING_POLICY else GROSS_COST_MULTIPLE

    @property
    def target(self):
        return (self.gross_multiple - 1) * self.cost

    @property
    def entry_target(self):
        return self.target if self.policy == COST_POLICY else None

    @property
    def max_loss(self):
        return self.structural_loss if self.structural_loss is not None else LOSS_COST_MULTIPLE * self.cost


@dataclass(frozen=True)
class Entry:
    key: tuple
    legs: tuple
    eta: float
    projected: float | None
    expiry: Expiry | None = None
    exit_plan: ExitPlan | None = None
    analysis: dict | None = None


@dataclass(frozen=True)
class Check:
    reason: str
    entry: Entry | None = None
    eta: float | None = None
    projected: float | None = None
    signal: bool = False
    required_net: float | None = None


def slope(x, y):
    ax, ay = mean(x), mean(y)
    variance = sum((a - ax) ** 2 for a in x)
    if variance:
        return sum((a - ax) * (b - ay) for a, b in zip(x, y)) / variance
    return None


@dataclass(frozen=True)
class PairFit:
    at: int
    beta: float
    center: float
    sigma: float
    decay: float | None


def fit_pair(history, at):
    starts = tuple(range(at - PAIR_LOOKBACK * MINUTE_MS, at, MINUTE_MS))
    if any(not all(t in history.get(key, {}) for t in starts) for key in (BTC, ETH)):
        return None
    btc, eth = ([log(history[key][t][4]) for t in starts] for key in (BTC, ETH))
    beta = slope(eth, btc)
    if beta is None or not 0.2 <= beta <= 4:
        return None
    residuals = [a - beta * b for a, b in zip(btc, eth)]
    center = mean(residuals)
    sigma = sqrt(mean((value - center) ** 2 for value in residuals))
    if sigma <= 0:
        return None
    return PairFit(at, beta, center, sigma, slope(residuals[:-1], residuals[1:]))


def funding_safe(keys, funding, now):
    return all(funding.get(key, 0) > now + HORIZON for key in keys)


def net_pnl(legs, prices):
    return sum(leg.pnl(price) for leg, price in zip(legs, prices))


def build_exit_plan(legs, books, prices, *, policy, invalidation=None, extra_cost=0.0):
    cost = max(0.0, -net_pnl(legs, prices), extra_cost)
    return ExitPlan(cost, tuple(books[leg.key].midpoint for leg in legs), invalidation, policy)


def entry_target_met(pnl, target):
    return pnl >= target if target is not None else pnl > 0


def pair_check(fit, books, funding, now, sizing, *, policy=FIRST_NET_POLICY):
    if not fit or fit.at != now // MINUTE_MS * MINUTE_MS:
        return Check("history")
    if not usable(books, (BTC, ETH), now):
        return Check("stale_book")
    residual = log(books[BTC].midpoint) - fit.beta * log(books[ETH].midpoint) - fit.center
    if abs(residual) < 2 * fit.sigma:
        return Check("no_setup")
    if not funding_safe((BTC, ETH), funding, now):
        return Check("funding_window", signal=True)
    if fit.decay is None or not 0 < fit.decay < 1:
        return Check("no_mean_reversion", signal=True)
    side = -1 if residual > 0 else 1
    legs = sizing.position(books, ((BTC, side, 1), (ETH, -side, fit.beta)))
    if legs is None:
        return Check("capital_or_order_limits", signal=True)
    prices = exit_prices(legs, books, now)
    if prices is None:
        return Check("book_depth", signal=True)
    immediate = net_pnl(legs, prices)
    plan = build_exit_plan(legs, books, prices, policy=policy) if policy != FIRST_NET_POLICY else None
    target = plan.entry_target if plan else None
    move = abs(residual) * legs[0].quantity * legs[0].entry
    needed = ((target or 0.0) - immediate) / move
    eta = log1p(-needed) / log(fit.decay) if 0 < needed < 1 else (0.0 if needed <= 0 else None)
    projected = immediate + move * (1 - fit.decay ** 15)
    if eta is None or eta > 15 or not entry_target_met(projected, target):
        reason = "edge_below_cost_multiple" if target is not None and projected > 0 else "profit_after_15m"
        return Check(reason, eta=eta, projected=projected, signal=True, required_net=target)
    return Check("eligible", Entry((fit.at, side), legs, eta, projected, exit_plan=plan), eta, projected, True, target)


@dataclass(frozen=True)
class Pullback:
    at: int
    side: int
    close: float
    typical_range: float
    invalidation: float | None = None


def pullbacks(bars):
    """Return the saved EMA21/50 pullback with a closed EMA20/50 15m filter."""
    fast = slow = higher_fast = higher_slow = None
    higher_count = 0
    higher_direction = 0
    last = None
    ranges = []
    setups = []
    for t, o, h, low, close, *_ in bars:
        if last is not None and t != last + STEP:
            fast = slow = higher_fast = higher_slow = None
            higher_count, higher_direction = 0, 0
            ranges.clear()
        last = t
        at = t + STEP
        if at % (3 * STEP) == 0:
            higher_fast = close if higher_fast is None else higher_fast + (close - higher_fast) * 2 / 21
            higher_slow = close if higher_slow is None else higher_slow + (close - higher_slow) * 2 / 51
            higher_count += 1
            higher_direction = (higher_fast > higher_slow) - (higher_fast < higher_slow)
        fast = close if fast is None else fast + (close - fast) * 2 / 22
        slow = close if slow is None else slow + (close - slow) * 2 / 51
        ranges.append((h - low) / close)
        if len(ranges) > 14:
            ranges.pop(0)
        if higher_count < 50:
            continue
        side = 1 if fast > slow and low <= fast < close and close > o else (
            -1 if fast < slow and h >= fast > close and close < o else 0)
        if side and side == higher_direction:
            typical = mean(ranges)
            if typical > 0:
                setups.append(Pullback(at, side, close, typical, low if side > 0 else h))
    return setups


def pullback_samples(bars, setups):
    closes = {row[0] + STEP: row[4] for row in bars}
    samples = {-1: [], 1: []}
    last_seen = 0
    for setup in setups:
        if setup.at < last_seen + HORIZON:
            continue
        future = [closes.get(setup.at + n * STEP) for n in (1, 2, 3)]
        if None in future:
            continue
        last_seen = setup.at
        moves = [setup.side * (value / setup.close - 1) / setup.typical_range for value in future]
        samples[setup.side].append(tuple(max(moves[:n]) for n in (1, 2, 3)))
    return samples


def pullback_check(key, setup, samples, books, funding, now, sizing, *, policy=FIRST_NET_POLICY):
    if setup is None or not 0 <= now - setup.at <= 45_000:
        return Check("no_setup")
    if not usable(books, (key,), now):
        return Check("stale_book", signal=True)
    book = books[key]
    if policy != FIRST_NET_POLICY and setup.invalidation is not None and invalidated(book, setup.side, setup.invalidation):
        return Check("setup_invalidated", signal=True)
    if not funding_safe((key,), funding, now):
        return Check("funding_window", signal=True)
    legs = sizing.position(books, ((key, setup.side, 1),))
    if legs is None:
        return Check("capital_or_order_limits", signal=True)
    leg, = legs
    prices = exit_prices(legs, books, now)
    if prices is None:
        return Check("book_depth", signal=True)
    comparable = samples[-100:]
    if len(comparable) < 12:
        return Check("calibration_too_small", signal=True)
    mid = book.midpoint
    drift = setup.side * (mid / setup.close - 1)
    current = leg.pnl(prices[0])
    plan = (build_exit_plan(legs, books, prices, policy=policy, invalidation=setup.invalidation)
            if policy != FIRST_NET_POLICY else None)
    target = plan.entry_target if plan else None
    sensitivity = leg.quantity * prices[0] * (1 - setup.side * leg.fee) * setup.close / mid
    expected = []
    for horizon in range(3):
        ranked = sorted(row[horizon] for row in comparable)
        lower_median = ranked[(len(ranked) - 1) // 2]
        expected.append(current + sensitivity * (lower_median * setup.typical_range - drift))
    for index, projected in enumerate(expected, 1):
        if entry_target_met(projected, target):
            eta = index * 5.0
            return Check("eligible", Entry((key, setup.at), legs, eta, projected, exit_plan=plan), eta, projected, True,
                         target)
    reason = "edge_below_cost_multiple" if target is not None and expected[-1] > 0 else "profit_after_15m"
    return Check(reason, projected=expected[-1], signal=True, required_net=target)


def invalidated(book, side, level):
    executable = book.bids[0][0] if side > 0 else book.asks[0][0]
    return side * (executable - level) <= 0


def carry_projection(legs, reference):
    spot, future = legs
    return spot.pnl(reference * (1 - SETTLEMENT_RESERVE - SLIPPAGE)) + future.pnl(reference)


def carry_check(expiry, books, now, sizing, *, policy=FIRST_NET_POLICY):
    if expiry is None:
        return Check("no_dated_contract")
    remaining = expiry.at - now
    eta = remaining / MINUTE_MS
    if remaining > (RECOVERY_LIMIT if policy == COST_POLICY else HORIZON):
        return Check("expiry_after_2m" if policy == COST_POLICY else "expiry_after_15m", eta=eta)
    if remaining <= 2 * EXIT_BUFFER:
        return Check("expiry_too_close", eta=eta)
    if not usable(books, (SPOT_BTC, expiry.key), now):
        return Check("stale_book", eta=eta, signal=True)
    legs = sizing.position(books, ((SPOT_BTC, 1, 1), (expiry.key, -1, 1)), same_quantity=True)
    if legs is None:
        return Check("capital_or_order_limits", eta=eta, signal=True)
    spot, _ = legs
    reference = books[SPOT_BTC].midpoint
    projected = carry_projection(legs, reference)
    plan = None
    if policy != FIRST_NET_POLICY:
        prices = exit_prices(legs, books, now)
        if prices is None:
            return Check("book_depth", eta=eta, signal=True)
        gross = spot.quantity * (books[expiry.key].midpoint - reference)
        plan = build_exit_plan(legs, books, prices, policy=policy, extra_cost=gross - projected)
    target = plan.entry_target if plan else None
    if not entry_target_met(projected, target):
        reason = "edge_below_cost_multiple" if target is not None and projected > 0 else "basis_does_not_cover_costs"
        return Check(reason, eta=eta, projected=projected, signal=True, required_net=target)
    return Check("eligible", Entry((expiry.symbol,), legs, eta, projected, expiry, plan), eta, projected, True, target)


@dataclass
class Position:
    entry: Entry
    at: int
    spot_exit: float | None = None
    spot_at: int | None = None
    liquidated: set = field(default_factory=set)
    progress: deque = field(default_factory=deque)
    was_positive: bool = False
    peak_net: float = 0.0
    exit_pending: str | None = None
    exit_triggered_at: int | None = None

    def request_exit(self, reason, now):
        if not self.exit_pending and reason:
            self.exit_pending = reason
            self.exit_triggered_at = now

    def cost_exit(self, books, prices, now):
        plan = self.entry.exit_plan
        legs = self.entry.legs
        pnl = net_pnl(legs, prices) if prices is not None else None
        if plan.policy == PULLBACK_BRACKET_POLICY:
            if invalidated(books[legs[0].key], legs[0].side, plan.invalidation):
                return "setup_invalidated"
            if pnl is not None and pnl >= plan.target:
                return "cost_target"
            return None
        movement = sum(leg.side * leg.quantity * (books[leg.key].midpoint - mid)
                       for leg, mid in zip(legs, plan.entry_mids))
        if pnl is not None:
            self.peak_net = max(self.peak_net, pnl)
            if pnl >= (plan.gross_multiple - 1) * max(plan.cost, movement - pnl):
                return "cost_target"
        if plan.invalidation is not None and invalidated(books[legs[0].key], legs[0].side, plan.invalidation):
            return "setup_invalidated"
        if (pnl is not None and pnl <= -plan.max_loss) or movement <= -ADVERSE_COST_FRACTION * plan.cost:
            return "adverse_stop"
        if plan.policy == TRAILING_POLICY:
            if pnl is not None and self.peak_net > 0 and pnl <= self.peak_net * TRAILING_PEAK_FRACTION:
                return "profit_pullback"
            return None

        self.progress.append((now, movement))
        while len(self.progress) > 1 and self.progress[1][0] <= now - RECOVERY_LOOKBACK:
            self.progress.popleft()
        if pnl is None:
            return None
        if pnl > 0:
            self.was_positive = True
            return None
        if self.was_positive:
            return "profit_reversed"
        age = now - self.at
        expiry = self.entry.expiry
        if (expiry and now < expiry.at <= self.at + RECOVERY_LIMIT
                and carry_projection(legs, books[SPOT_BTC].midpoint) >= plan.target):
            return None
        if age >= RECOVERY_LIMIT - EXIT_BUFFER:
            return "recovery_timeout"
        if age >= MINUTE_MS:
            previous_at, previous_move = self.progress[0]
            is_recovering = (now - previous_at >= RECOVERY_LOOKBACK
                             and movement - previous_move >= RECOVERY_COST_FRACTION * plan.cost)
            if not is_recovering:
                return "no_recovery"
        return None


@dataclass
class PaperLane:
    capital: CapitalSettings = field(default_factory=CapitalSettings)
    active: Position | None = None
    used: set = field(default_factory=set)
    events: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    blocked: bool = False
    stopped_pair_side: int | None = None
    realized: Decimal = field(default_factory=lambda: Decimal(0))

    @property
    def balance(self):
        return self.capital.balance + self.realized

    def consider(self, check, now, entry_allowed):
        if check.reason == "no_setup":
            self.stopped_pair_side = None
        if check.entry and self.stopped_pair_side is not None and self._is_pair(check.entry):
            if check.entry.legs[0].side == self.stopped_pair_side:
                self.counts["same_pair_setup_after_stop"] += 1
                return
            self.stopped_pair_side = None
        self.counts[check.reason] += 1
        if self.active or self.blocked or not entry_allowed or check.entry is None or check.entry.key in self.used:
            return
        entry = check.entry
        target = entry.exit_plan.entry_target if entry.exit_plan else None
        visual_signal = (entry.projected is None and check.reason == "eligible" and entry.exit_plan
                         and entry.exit_plan.policy == PULLBACK_BRACKET_POLICY)
        if not 0 <= entry.eta <= 15 or (not visual_signal and
                                       (entry.projected is None or not entry_target_met(entry.projected, target))):
            return
        reserved = sum(decimal(leg.allocated) for leg in entry.legs)
        if reserved > self.balance:
            return
        self.active = Position(entry, now)
        self.used.add(entry.key)
        self.events.append({"event": "entry", "at": now, "eta_min": entry.eta, "projected": entry.projected,
                            "balance_usdt": float(self.balance), "reserved_usdt": float(reserved),
                            "legs": [{"category": leg.key[0], "symbol": leg.key[1], "side": leg.side,
                                      "quantity": leg.quantity, "price": leg.entry,
                                      "leverage": leg.leverage, "margin_usdt": leg.margin,
                                      "liquidation_price": leg.liquidation} for leg in entry.legs]})
        if plan := entry.exit_plan:
            self.events[-1].update(round_trip_cost=plan.cost, net_target=plan.target,
                                   planned_max_loss=plan.max_loss, invalidation_price=plan.invalidation,
                                   policy=plan.policy)
        if entry.analysis is not None:
            self.events[-1]["analysis"] = entry.analysis

    def advance(self, books, settlements, now, marks=None):
        position = self.active
        if position is None:
            return
        entry = position.entry
        end = position.at + HORIZON
        marks = marks or {}
        position.liquidated.update(leg.key for leg in entry.legs if leg.liquidation is not None and leg.key in marks
                                  and leg.side * (marks[leg.key] - leg.liquidation) <= 0)
        if position.liquidated:
            deadline = entry.expiry.at if entry.expiry else end
            prices = self._liquidation_prices(position, books, now)
            if prices is not None and now <= deadline:
                self._close(prices, now, "liquidation", now)
                return
            if now >= deadline:
                self._incomplete(now, "liquidation_missing_book")
            return
        if entry.exit_plan and position.spot_exit is None and now <= end and (not entry.expiry or now < entry.expiry.at):
            keys = [leg.key for leg in entry.legs]
            can_settle = False
            if usable(books, keys, now):
                prices = exit_prices(entry.legs, books, now)
                if not position.exit_pending:
                    position.request_exit(position.cost_exit(books, prices, now), now)
                if position.exit_pending and prices is not None:
                    self._close(prices, now, position.exit_pending, now)
                    return
                can_settle = entry.expiry is not None and now >= entry.expiry.at - EXIT_BUFFER
            if (entry.exit_plan.policy == COST_POLICY and not can_settle and not position.was_positive
                    and now - position.at >= RECOVERY_LIMIT - EXIT_BUFFER):
                position.request_exit("recovery_timeout", now)
            if position.exit_pending and entry.expiry and now >= entry.expiry.at - EXIT_BUFFER:
                self._incomplete(now, "stop_missing_book_before_settlement")
                return
        if entry.expiry:
            expired = entry.expiry.at
            if position.spot_exit is None and now >= expired - EXIT_BUFFER:
                if now <= expired and usable(books, (SPOT_BTC,), now):
                    position.spot_exit = books[SPOT_BTC].price(-1, entry.legs[0].quantity)
                    if position.spot_exit is not None:
                        position.spot_at = now
                elif now > expired:
                    self._incomplete(now, "expiry_missing_spot_quote")
            if position.spot_exit is not None and entry.expiry.symbol in settlements and now >= expired:
                self._close((position.spot_exit, settlements[entry.expiry.symbol]), expired, "settlement", now)
            return
        if now > end:
            self._incomplete(now, "deadline_missed")
            return
        prices = exit_prices(entry.legs, books, now)
        if prices is None:
            if now == end:
                self._incomplete(now, "deadline_missing_book")
            return
        pnl = net_pnl(entry.legs, prices)
        if entry.exit_plan:
            if now >= end - EXIT_BUFFER:
                self._close(prices, now, position.exit_pending or "time_limit", now)
        elif pnl > 0 or now >= end - EXIT_BUFFER:
            self._close(prices, now, "profit" if pnl > 0 else "time_limit", now)

    @staticmethod
    def _is_pair(entry):
        return tuple(leg.key for leg in entry.legs) == (BTC, ETH)

    @staticmethod
    def _liquidation_prices(position, books, now):
        remaining = tuple(leg for leg in position.entry.legs if leg.key not in position.liquidated
                          and not (leg.key == SPOT_BTC and position.spot_exit is not None))
        quotes = exit_prices(remaining, books, now) if remaining else ()
        if quotes is None:
            return None
        quoted = {leg.key: price for leg, price in zip(remaining, quotes)}
        if position.spot_exit is not None:
            quoted[SPOT_BTC] = position.spot_exit
        return tuple(float(bankruptcy_price(decimal(leg.entry), leg.leverage, leg.side)) if leg.key in position.liquidated
                     else quoted[leg.key] for leg in position.entry.legs)

    def _close(self, prices, at, reason, observed_at):
        position = self.active
        pnl = net_pnl(position.entry.legs, prices)
        self.realized += decimal(pnl)
        self.events.append({"event": "close", "at": at, "observed_at": observed_at, "entry_at": position.at,
                            "reason": reason, "duration_ms": at - position.at, "net": pnl,
                            "exit_prices": prices, "spot_exit_at": position.spot_at,
                            "balance_usdt": float(self.balance)})
        if plan := position.entry.exit_plan:
            self.events[-1].update(triggered_at=position.exit_triggered_at or at,
                                   exceeded_planned_loss=pnl < -plan.max_loss)
            if plan.policy == TRAILING_POLICY:
                self.events[-1].update(peak_net=position.peak_net, trail_floor=position.peak_net * TRAILING_PEAK_FRACTION)
            if self._is_pair(position.entry) and (reason in {"adverse_stop", "profit_reversed", "no_recovery", "recovery_timeout"}
                                                   or (reason == "profit_pullback" and pnl < 0)):
                self.stopped_pair_side = position.entry.legs[0].side
        self.active = None

    def _incomplete(self, now, reason):
        position = self.active
        self.events.append({"event": "incomplete", "at": now, "entry_at": position.at, "reason": reason,
                            "triggered_at": position.exit_triggered_at, "pending_exit": position.exit_pending})
        self.blocked = True
        self.active = None
