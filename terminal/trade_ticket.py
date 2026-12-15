"""Exact text values for pasting a virtual signal's levels into an order ticket."""

from decimal import Decimal, InvalidOperation


def fixed(value):
    if value is None:
        return ""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return ""
    return format(number.normalize(), "f") if number.is_finite() else ""


def copy_values(signal):
    side = signal.get("action")
    if side not in ("LONG", "SHORT") or signal.get("entry_low") is None:
        return {}
    low, high = map(fixed, (signal["entry_low"], signal.get("entry_high", signal["entry_low"])))
    exact = low == high
    fields = {
        "symbol": signal["symbol"], "entry": low if exact else "",
        "entry_range": low if exact else f"{low}–{high}",
        "quantity": fixed(signal.get("quantity")), "stop": fixed(signal.get("stop_loss")),
        "target": fixed(signal.get("take_profit")),
    }
    leverage = f" · {signal['leverage']}×" if signal.get("leverage") else ""
    lines = [f"{fields['symbol']} · {side}{leverage}"]
    lines.extend(f"{label} {fields[key]}" for key, label in
                 (("entry_range", "Лимит" if signal.get("entry_kind") == "POST_ONLY" else "Вход"),
                  ("quantity", "Количество"), ("stop", "Стоп"), ("target", "Цель"))
                 if fields[key])
    return {**fields, "plan": "\n".join(lines)}
