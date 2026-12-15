"""USDT paper capital, exchange quantity filters and isolated reserve calculations."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from math import lcm

MAX_LEVERAGE = 150


def decimal(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("Ожидалось число")
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Ожидалось число") from exc
    if not amount.is_finite():
        raise ValueError("Ожидалось конечное число")
    return amount


@dataclass(frozen=True)
class CapitalSettings:
    balance: Decimal = Decimal("50")
    leverage: int = 10

    def __post_init__(self):
        balance = decimal(self.balance)
        if not Decimal("0.01") <= balance <= Decimal("1000000000"):
            raise ValueError("Баланс должен быть от 0,01 до 1 000 000 000 USDT")
        leverage = decimal(self.leverage)
        if leverage != leverage.to_integral_value() or not 1 <= leverage <= MAX_LEVERAGE:
            raise ValueError(f"Плечо должно быть целым числом от 1× до {MAX_LEVERAGE}×")
        object.__setattr__(self, "balance", balance)
        object.__setattr__(self, "leverage", int(leverage))


@dataclass(frozen=True)
class RiskTier:
    notional_max: Decimal
    leverage_max: Decimal
    maintenance: Decimal
    deduction: Decimal


@dataclass(frozen=True)
class Lot:
    step: Decimal
    quantity_min: Decimal
    notional_min: Decimal
    max_market_quantity: Decimal | None = None
    max_leverage: Decimal | None = None
    maintenance: Decimal | None = None
    tiers: tuple[RiskTier, ...] = ()
    price_step: Decimal | None = None

    def __post_init__(self):
        if self.step <= 0 or self.quantity_min < 0 or self.notional_min < 0:
            raise ValueError("Некорректные торговые ограничения Bybit")

    @classmethod
    def from_bybit(cls, category, instrument, tiers=()):
        lot = instrument["lotSizeFilter"]
        if category == "spot":
            return cls(decimal(lot["basePrecision"]), decimal(lot["minOrderQty"]), decimal(lot["minOrderAmt"]),
                       decimal(lot.get("maxMarketOrderQty") or lot["maxOrderQty"]))
        risk = sorted((RiskTier(decimal(row["riskLimitValue"]), decimal(row["maxLeverage"]),
                                decimal(row["maintenanceMargin"]), decimal(row.get("mmDeduction") or 0))
                       for row in tiers), key=lambda tier: tier.notional_max)
        return cls(decimal(lot["qtyStep"]), decimal(lot["minOrderQty"]), decimal(lot["minNotionalValue"]),
                   decimal(lot["maxMktOrderQty"]), decimal(instrument["leverageFilter"]["maxLeverage"]),
                   tiers=tuple(risk), price_step=decimal(instrument["priceFilter"]["tickSize"])
                   if "priceFilter" in instrument else None)

    def bound(self, quantity, entry, leverage):
        if self.max_market_quantity is not None:
            quantity = min(quantity, self.max_market_quantity)
        if self.tiers:
            limit = max((tier.notional_max for tier in self.tiers if leverage <= tier.leverage_max), default=Decimal(0))
            quantity = min(quantity, limit / entry)
        return floor_quantity(quantity, self.step)

    def validate(self, quantity, entry, leverage):
        if self.max_leverage is not None and leverage > self.max_leverage:
            raise ValueError("Плечо превышает допустимое для контракта")
        if quantity < self.quantity_min or quantity * entry < self.notional_min:
            raise ValueError("Бюджет не покрывает минимальный объём ордера Bybit")
        if self.bound(quantity, entry, leverage) != quantity:
            raise ValueError("Количество не соответствует допустимому шагу или лимиту Bybit")


def floor_quantity(quantity, step):
    return (quantity / step).to_integral_value(rounding=ROUND_DOWN) * step


def shared_step(a, b):
    unit = min(Decimal(1).scaleb(a.as_tuple().exponent), Decimal(1).scaleb(b.as_tuple().exponent))
    return lcm(int(a / unit), int(b / unit)) * unit


def close_fee_reserve(notional, leverage, fee, side, *, spot=False):
    return fee * (notional if spot else bankruptcy_price(notional, leverage, side))


def order_capital(notional, leverage, fee, side, *, spot=False):
    margin = notional if spot else notional / leverage
    return margin + notional * fee + close_fee_reserve(notional, leverage, fee, side, spot=spot)


def liquidation_level(entry, quantity, leverage, side, lot):
    """Isolated mark threshold with a separate fee reserve and no added margin."""
    if lot is None:
        return None
    tier = next((item for item in lot.tiers if entry * quantity <= item.notional_max), None)
    maintenance = tier.maintenance if tier else lot.maintenance
    if maintenance is None:
        return None
    deduction = tier.deduction if tier else Decimal(0)
    numerator = bankruptcy_price(entry, leverage, side) - side * deduction / quantity
    level = numerator / (1 - side * maintenance)
    return level if level > 0 else None


def bankruptcy_price(entry, leverage, side):
    return entry * (1 - Decimal(side) / leverage)
