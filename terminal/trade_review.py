"""Explain paper results from observed price movement and executed rules."""

from math import isfinite

VERSION = 1


def measured(trade, key):
    value = trade.get(key)
    return value if type(value) in (int, float) and isfinite(value) else None


def cash(value, *, signed=False):
    rendered = f"{value:+.6f}" if signed else f"{value:.6f}"
    return rendered.rstrip("0").rstrip(".").replace(".", ",") + " USDT"


def observe_exit_net(trade, value):
    best = trade.get("best_observed_net")
    worst = trade.get("worst_observed_net")
    trade["best_observed_net"] = value if best is None else max(best, value)
    trade["worst_observed_net"] = value if worst is None else min(worst, value)


def review_trade(trade):
    gross = measured(trade, "pnl_gross")
    net = measured(trade, "pnl_net")
    cost = gross - net if gross is not None and net is not None else None
    peak = measured(trade, "peak_net")
    best = measured(trade, "best_observed_net")
    worst = measured(trade, "worst_observed_net")
    reason = trade.get("close_reason")
    if reason == "BUFFERED_TRAIL":
        peak_bps = measured(trade.get("protection_state", {}), "peak_closed_bps")
        notional = measured(trade, "notional")
        if peak_bps is not None and notional:
            peak = peak_bps * notional / 10_000
    matched = bool((trade.get("knowledge_context") or {}).get("scenario"))
    facts = {
        "gross_usdt": gross, "net_usdt": net, "cost_usdt": cost, "fees_usdt": measured(trade, "fees"),
        "spread_usdt": measured(trade, "spread_cost"), "slippage_usdt": measured(trade, "slippage_cost"),
        "observed_best_net_usdt": best if best is not None else peak if peak and peak > 0 else None,
        "observed_worst_net_usdt": worst, "trailing_peak_usdt": peak,
        "coverage_gap": bool(trade.get("coverage_gap")),
    }
    worked, review = [], []
    if net is None:
        result, driver = "unpriced", "missing_exit_quote"
        explanation = "Итог сделки неизвестен. Подходящей котировки для расчёта выхода не было."
        review.append({"code": "market_data", "text": "Проверить поток котировок в момент выхода."})
    else:
        result = "win" if net > 0 else "loss" if net < 0 else "flat"
        if reason == "LIQUIDATION":
            driver = "liquidation"
            explanation = "Позиция дошла до расчётной ликвидации по маржинальной цене."
        elif gross is None:
            driver = "unattributed"
            explanation = "Чистый итог известен. Для разбора вклада движения цены и издержек не хватает данных."
        elif net > 0 and gross > 0:
            driver = "favorable_move"
            explanation = (f"Вход по направлению движения дал {cash(gross, signed=True)} до издержек. "
                           f"После издержек осталось {cash(net, signed=True)}.")
        elif gross < 0:
            driver = "adverse_move"
            explanation = (f"Движение цены против позиции дало {cash(gross, signed=True)} до издержек. "
                           f"Чистый итог {cash(net, signed=True)}.")
        elif net <= 0 and cost > 0:
            driver = "costs_absorbed_move"
            explanation = (f"Движение цены дало {cash(gross, signed=True)}. Издержки составили {cash(cost)}. "
                           f"Чистый итог {cash(net, signed=True)}.")
        else:
            driver = "flat" if net == 0 else "unattributed"
            explanation = f"Чистый итог {cash(net, signed=True)}."

        if gross is not None and gross > 0 and reason != "LIQUIDATION":
            worked.append({"code": "direction", "text": "К выходу цена была на стороне выбранного направления."})
        if reason == "SL":
            worked.append({"code": "stop_executed", "text": "Выход сработал по запланированному стопу."})
            if matched and net < 0:
                review.append({"code": "entry_invalidated",
                               "text": "Сценарий входа сорвался. Цена пересекла уровень, защищавший позицию."})
        elif reason == "SETUP_FAILED":
            review.append({"code": "entry_invalidated",
                           "text": "Закрытия минутных интервалов подтвердили возврат за уровень входа. "
                                   "Позиция закрылась до структурного стопа."})
        elif reason in ("TP", "COST_TARGET"):
            worked.append({"code": "target_reached", "text": "Цена достигла условия выхода по цели."})
        elif reason in ("PROFIT_PULLBACK", "BUFFERED_TRAIL") and peak is not None and peak > 0:
            if net < 0:
                review.append({"code": "trailing_exit_lost_profit",
                               "text": f"Откат отслеживался от чистого пика {cash(peak, signed=True)}. "
                                       f"К моменту исполнения выход уже давал {cash(net, signed=True)}."})
            elif net > 0:
                worked.append({"code": "trailing_exit_kept_profit",
                               "text": f"Выход по откату сохранил {cash(net, signed=True)} "
                                       f"из наблюдавшегося пика {cash(peak, signed=True)}."})
        elif reason == "NET_PROFIT_30M":
            worked.append({"code": "net_profit_30m", "text": "После 30 минут зафиксирован чистый плюс с учётом издержек."})
        elif reason == "TIME":
            if net < 0:
                review.append({"code": "time_exit_loss",
                               "text": "К концу отведённого времени вход остался убыточным, выход сработал по времени."})
            elif net > 0:
                worked.append({"code": "time_exit_profit", "text": "По лимиту времени зафиксирован чистый плюс."})
        elif reason == "LIQUIDATION":
            review.append({"code": "liquidation_risk", "text": "Позиция дошла до ликвидации. Проверить размер позиции и защитный стоп."})

        planned_risk = measured(trade, "risk_usdt")
        if reason == "SL" and planned_risk is not None and net < -planned_risk:
            review.append({"code": "risk_overshoot",
                           "text": f"Фактический убыток {cash(-net)} превысил расчётный риск {cash(planned_risk)}."})
        if driver == "costs_absorbed_move":
            review.append({"code": "move_too_small_for_costs",
                           "text": "Движение к выходу оказалось слишком слабым, чтобы покрыть издержки."})

    return {"version": VERSION, "result": result, "driver": driver, "explanation": explanation,
            "worked": worked, "review": review, "facts": facts}
