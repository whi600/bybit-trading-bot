"""Summarize all catalog entries and their full result files."""
import json
from pathlib import Path

from catalog_signals import NAMES
from fetch_catalog_market import OUT, SYMBOLS

ROOT=OUT.parent
END_PERIODS=("late_a","late_b")
SETTINGS={"document":"описание","relaxed":"мягче","strict":"строже"}

def read(name):
    return json.loads((ROOT/(name+".json")).read_text(encoding="utf-8"))

def aggregate(rows):
    result={"wins":0,"closed":0,"net_marked":0.}
    for row in rows:
        for key in result:
            result[key]+=row[key]
    if not 0<=result["wins"]<=result["closed"]:
        raise ValueError("Inconsistent outcome counts")
    return result

def amount(x):
    return f"{x:+.2f}".replace("-", "−").replace(".", ",")

def outcome(v):
    return f"{v['wins']} / {v['closed']} · {amount(v['net_marked'])}"

def label(value):
    setting,exit=value.split("/",1)
    return SETTINGS[setting]+" · "+exit

def main():
    direction=read("directional")
    tick=read("microstructure")
    portfolio=read("portfolio")
    cross=read("cross-venue")
    days=list(tick["days"].values())
    main_rules={int(n) for n in direction["results"] if int(n)<=50}
    micro_rules=set.intersection(*(set(map(int,x["results"])) for x in days)) | {38}
    assert len(days)==2 and tick["liquidations"]["populated_5m_buckets"]>0
    assert set.union(main_rules,micro_rules,set(map(int,portfolio)),{45})==set(range(1,51))
    assert all(s["synchronized_snapshots"]>0 for s in cross.values())
    def later(option,slip):
        return aggregate(option[x][slip] for x in END_PERIODS)
    count=sum(map(len,direction["results"].values()))
    mquotes=sum(book["quote_count"] for day in days for book in day["books"].values())
    mtrades=sum(v for day in days for v in day["trades"].values())
    main_summary={}
    for n,row in direction["results"].items():
        fixed=direction["chosen_by_early_only"].get(n)
        key=fixed or "document/3:1"
        v=row[key]
        main_summary[int(n)]={
            "key":key,"locked":bool(fixed),"early":v["early"]["1"],"later":later(v,"1"),"stress":later(v,"2"),
        }
    best=max((n for n in main_rules if main_summary[n]["locked"]),
             key=lambda n:main_summary[n]["later"]["net_marked"])
    exploratory=[(later(v,"1"),later(v,"2"),int(n),key) for n,row in direction["results"].items()
                 for key,v in row.items() if int(n)<=50]
    top=max(exploratory,key=lambda x:x[0]["net_marked"])
    target=[(n,k) for a,b,n,k in exploratory if a["closed"] and a["wins"]/a["closed"]>=.70 and a["net_marked"]>0]
    out=[
        "# Проверка 50 фьючерсных стратегий",
        "",
        "Все 50 пунктов получили результат. Четыре группы используют разные модели исполнения и объём данных. "
        "Все сделки виртуальные. Сравнение выполнено отдельными скриптами Python.",
        "",
        f"В общем свечном прогоне проверены 38 пунктов и три дополнительных варианта отката, всего {count} комбинаций. "
        f"Число направленных комбинаций, которые одновременно дали от 70% закрытий в плюс "
        f"и положительный итог на двух поздних отрезках, — {len(target)}.",
        f"У лучшего правила, выбранного на ранних данных, №{best} «{NAMES[best]}», поздний итог "
        f"**{amount(main_summary[best]['later']['net_marked'])} USDT**. Наилучший результат после перебора поздних данных "
        f"показал №{top[2]} «{NAMES[top[2]]}» в настройке {label(top[3])} — "
        f"**{outcome(top[0])} USDT**. Этот вариант отобран ретроспективно.",
        "",
        "В таблицах одна ячейка показывает **плюс / закрыто · чистый итог в USDT**. Итог включает оценку открытой позиции на границе периода, где она была.",
        "",
        "## Откат и фильтр 15 минут",
        "",
        "| Правило | Отбор · 1 б.п. | Поздние · 1 б.п. | Поздние · 2 б.п. |",
        "| --- | ---: | ---: | ---: |",
    ]
    for n in (9,51,52,53):
        row=direction["results"][str(n)]["document/3:1"]
        out.append(f"| {NAMES[n]} | {outcome(row['early']['1'])} | {outcome(later(row,'1'))} | {outcome(later(row,'2'))} |")
    out += [
        "",
        "№9 использует EMA 21/50 из справочника. Для старого правила EMA 9/21 применён порог амплитуды 0,30%. "
        "В каждом сравнении единственная дополнительная проверка входа — направление EMA 20/50 по закрытым свечам 15 минут. "
        "Подтверждение старшего графика сократило убыток старой версии, прибыль на позднем периоде не появилась.",
        "",
        "## Направленные правила на свечах и открытом интересе",
        "",
        "| № | Стратегия | Правила входа и выхода | Отбор · 1 б.п. | Поздние · 1 б.п. | Поздние · 2 б.п. |",
        "| ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for n in sorted(main_rules):
        item=main_summary[n]
        setting=label(item["key"]) if item["locked"] else label(item["key"])+" · мало сделок для отбора"
        out.append(f"| {n} | {NAMES[n]} | {setting} | {outcome(item['early'])} | {outcome(item['later'])} | {outcome(item['stress'])} |")
    out += [
        "",
        "Отбор 24 сентября – 23 октября. Поздние отрезки 24 октября – 7 ноября и 8–23 ноября. "
        "Периоды указаны в UTC. Для каждой семьи вариант выбирается по худшему из двух ранних итогов при 1 и 2 б.п. проскальзывания. "
        "Для отбора требуется по 30 закрытий в обоих ранних прогонах. Выходы 5, 10, 20 минут сравнивались с позицией до стопа или цели 3:1. "
        "Мягкий и строгий пороги применялись там, где правило использует соответствующий параметр. Одинаковые сигналы учитывались один раз.",
        "",
        "## Стакан, лента и ликвидации",
        "",
        f"За 20 и 23 ноября восстановлены {mquotes:,} снимков стакана с шагом 2 секунды и обработаны {mtrades:,} сделок Bybit."
        .replace(","," "),
        "",
        "| № | Стратегия | Основное исполнение | Обычные издержки | Повышенные издержки |",
        "| ---: | --- | --- | ---: | ---: |",
    ]
    for n in (31,32,39,40):
        vals=[aggregate(day["results"][str(n)]["document"][f"3:1/{s}"] for day in days) for s in (1,2)]
        out.append(f"| {n} | {NAMES[n]} | Цель 3:1, 20 и 23 ноября | {outcome(vals[0])} | {outcome(vals[1])} |")
    liq=tick["liquidations"]["results"]["document"]
    out.append(f"| 38 | {NAMES[38]} | Цель 3:1, 1–6 августа | {outcome(liq['3:1/1'])} | {outcome(liq['3:1/2'])} |")
    mm=[aggregate(day["results"]["46"][symbol][f"10bp/{s}"] for day in days for symbol in SYMBOLS)
        for s in (1,2)]
    out.append(f"| 46 | {NAMES[46]} | Отступ 10 б.п., 20 и 23 ноября | {outcome(mm[0])} | {outcome(mm[1])} |")
    absorption_closed=sum(day["results"]["40"]["document"]["3:1/1"]["net"] for day in days)
    out += [
        "",
        "Августовские ликвидации из публичной записи обрабатывались отдельно и исполнялись по минутным свечам. "
        f"По закрытым сделкам поглощение дало {amount(absorption_closed)} USDT. "
        "Положительная оценка в таблице появилась за счёт позиции, открытой на границе одного из дней. "
        "Маркетмейкинг приближённо засчитывает лимит только при проходе фактических сделок сквозь цену заявки. "
        "Очередь, частичные исполнения и объём нашей заявки внутри очереди не восстанавливались.",
        "",
        "## Сделки с двумя позициями и сетка",
        "",
        "| № | Стратегия | Контрольная настройка | Отбор · 1 б.п. | Поздние · 1 б.п. | Поздние · 2 б.п. |",
        "| ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for n,setting,hours in ((41,"Динамический хедж и отклонение 2σ",None),(42,"Равные доли и отклонение 2σ",None),
                            (43,"Положительный funding, до 96 ч","96"),(47,"Шаг сетки 20 б.п.","20")):
        def portfolio_aggregated(phases,slip):
            values=[]
            for phase in phases:
                block=portfolio[str(n)][f"{phase}/{slip}"]
                if hours:
                    values.extend(block[symbol][hours] for symbol in SYMBOLS)
                else:
                    values.append(block["document"])
            return aggregate(values)
        out.append(f"| {n} | {NAMES[n]} | {setting} | {outcome(portfolio_aggregated(('early',),1))} | "
                   f"{outcome(portfolio_aggregated(END_PERIODS,1))} | {outcome(portfolio_aggregated(END_PERIODS,2))} |")
    out += [
        "",
        "В стратегиях №43 и №47 результаты по BTC и ETH складываются из независимых прогонов. "
        "В арбитраже funding проверена покупка спота и продажа бессрочного контракта при положительной последней ставке, с равным количеством актива в обеих позициях. "
        "Сетка исполнена приближённо по проходу цены за лимит в минутной свече. При неоднозначном порядке событий внутри свечи используется консервативная обработка.",
        "",
        "### №44 Cash and Carry",
        "",
        "| Окно поиска входа до экспирации | 1 б.п. | 2 б.п. |",
        "| --- | ---: | ---: |",
    ]
    for hours,v in portfolio["44"]["delivery"].items():
        out.append(f"| {hours} ч | {outcome(v['1'])} | {outcome(v['2'])} |")
    out += [
        "",
        "Проверены три закрытые экспирации BTC от 6, 13 и 20 ноября. Закрытие фьючерса рассчитано по опубликованной цене поставки Bybit. "
        "Спот учитывался по часовой цене и заданным издержкам. Объём спота и фьючерса одинаковый в BTC. "
        "Комиссия на поставку принята по такерской ставке в модели. Выборка из трёх расчётов слишком мала для оценки устойчивости.",
        "",
        "### №45 Cross-Exchange Arbitrage",
        "",
        "| Пара | Синхронных снимков | Лучший спред после расчётных издержек, б.п. | Сигналов в плюс |",
        "| --- | ---: | ---: | ---: |",
    ]
    for sym in SYMBOLS:
        q=cross[sym]
        out.append(f"| {sym} | {q['synchronized_snapshots']} | {amount(q['maximum_edge_after_round_trip_cost_bps'])} | {q['screened_positive']} |")
    out += [
        "",
        "Около 160 секунд публичных котировок Bybit и Binance. Снимки сопоставлены в пределах 300 мс по времени биржи. "
        "В расчёт вошли доступный размер и условные расходы на четыре исполнения. Это короткий онлайн-скрининг, "
        "плюсовых возможностей для виртуального исполнения не обнаружено. Исторический файл Binance за нужный день оказался недоступен.",
        "",
        "## Допущения и исходники",
        "",
        "Номинал 1 000 USDT. В основном свечном тесте спред принят равным 1 б.п. и комиссия фьючерсов 5,5 б.п. за сторону. "
        "В тестах по стакану спред берётся из котировки. Funding рассчитан из исторических ставок и mark-цен. "
        "При касании стопа и цели в одной минутной свече первым засчитывается стоп. "
        "При повышении издержек цель 3:1 пересчитывается, поэтому состав сделок может отличаться. "
        "Актуальная цена фактической сделки и ограничения биржевого счёта могут отличаться от модели.",
        "",
        "[Все комбинации направленных правил](directional.json) · [Стакан и ликвидации](microstructure.json) · "
        "[Арбитраж, фондирование и сетка](portfolio.json) · [Онлайн-снимки двух бирж](cross-venue.json)",
        "",
        "[Свечи Bybit](https://bybit-exchange.github.io/docs/v5/market/kline) · "
        "[Стакан Bybit](https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook) · "
        "[Открытый интерес](https://bybit-exchange.github.io/docs/v5/market/open-interest) · "
        "[История ставок funding](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate) · "
        "[Цена поставки](https://bybit-exchange.github.io/docs/v5/market/delivery-price) · "
        "[Архив ликвидаций](https://huggingface.co/datasets/ochinimus/crypto-liquidation-ticks)",
    ]
    (ROOT/"REPORT.md").write_text("\n".join(out)+"\n",encoding="utf-8")
    print(f"Report verified: 50 catalog IDs, {count} directional configurations, {mquotes} depth samples, {mtrades} trades")

if __name__=="__main__":
    main()
