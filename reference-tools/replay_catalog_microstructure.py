"""Replay catalog signals requiring transactions, reconstructed books, or liquidations."""
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
import csv
from datetime import date
from decimal import Decimal
import json
from statistics import median

from catalog_signals import DAY, MINUTE, NAMES, SCALES, pivots, sign
from replay_catalog import EXITS, FEE, NOTIONAL, ORIGIN, ROOT, Market, evaluate, load, metrics
from fetch_catalog_market import OUT, SYMBOLS
from strategy_signals import Signal
from strategy_tournament import Engine, HistoryMarket, Profile, RiskSettings, Tape, replay_trade

LAST_DAYS=(20,23)
RULES=(31,32,39,40)
PROFILE=Profile("3:1","3",1.)
HOUR=60*MINUTE

def utc(text):
    return (date.fromisoformat(text)-ORIGIN).days*DAY

def blocked_range(tape, at, end, max_ms=8_000):
    i=bisect_left(tape.times,at)
    return i if i<len(tape.times) and tape.times[i]<end and tape.times[i]-at<=max_ms else None

def replay(entries, tapes, markets, start, end, exit_type, slip):
    portfolio=[]
    available=start
    cost=slip/10_000
    skipped=0
    with closing(Engine(HistoryMarket(),":memory:",risk=RiskSettings(slippage_bps=Decimal(slip)))) as engine:
        for at,s,d in sorted(set(entries)):
            if not start<=at<end or at<available:
                continue
            tape=tapes[s]
            i=blocked_range(tape,at+2_000,end)
            if i is None:
                skipped+=1
                continue
            t=tape.times[i]
            bid,ask=tape.bids[i],tape.asks[i]
            entry=(ask if d>0 else bid)*(1+d*cost)
            qty=NOTIONAL/entry
            if exit_type=="3:1":
                atr=markets[s].atr.get(at//(5*MINUTE)*(5*MINUTE),0)
                signal=Signal(at,s,d,(bid+ask)/2,atr)
                m=markets[s]
                trade=replay_trade(signal,i,tape,(m.funding_times,m.funding_sums),engine,PROFILE,end)
                if trade:
                    available=end if trade["exit"]=="WINDOW_END_MARK" else trade["exit_at"]+1
                    if trade["gap"]:
                        skipped+=1
                    else:
                        portfolio.append((available,trade["net"],
                                          "mark" if trade["exit"]=="WINDOW_END_MARK" else trade["exit"],
                                          (trade["exit_at"]-trade["entry_at"])/MINUTE))
                continue
            due=t+int(exit_type[:-1])*MINUTE
            j=blocked_range(tape,due,end)
            if j is None and due<end:
                available=due
                skipped+=1
                continue
            reason="time" if j is not None else "mark"
            j=j if j is not None else len(tape.times)-1
            finished=tape.times[j]
            available=end if reason=="mark" else finished
            if tape.has_gap(i,j) or (reason=="mark" and end-finished>10_000):
                skipped+=1
                continue
            exit_price=(tape.bids[j] if d>0 else tape.asks[j])*(1-d*cost)
            pnl=qty*(d*(exit_price-entry)-FEE*(entry+exit_price))
            pnl-=markets[s].funding_fee(t,finished,qty,d)
            portfolio.append((finished,pnl,reason,(finished-t)/MINUTE))
    return {**metrics(portfolio),"skipped_data":skipped}

def signals(m, flow, depth, day, factor):
    est=defaultdict(list)
    s=m.symbol
    interests={}
    over=0
    for t,b,a,v in depth:
        side=sign(v) if abs(v)>=.2*factor else 0
        before=over
        last=interests.get("last")
        over=(over+side if side and sign(over)==side and last is not None and t-last==2_000 else side)
        interests["last"]=t
        if abs(over)==3 and abs(before)!=3:
            est[31].append((t,s,side))
    minute={t:(d,v) for t,d,v in flow["minute"]}
    bands={t:(lo,hi) for t,lo,hi in flow["bands"]}
    rows=[b for b in m.five if day<=b[0]<day+DAY]
    accumulated=0.
    cvd=[]
    seen={}
    waiting={}
    active_flows=[]
    for i,(t,o,h,l,c,*_) in enumerate(rows):
        at=t+5*MINUTE
        now=[minute.get(x,(0,0)) for x in range(t,at,MINUTE)]
        signed=sum(x[0] for x in now)
        qty=sum(x[1] for x in now)
        accumulated+=signed
        cvd.append(accumulated)
        active_flows.append(qty)
        for tilt in pivots(rows,i):
            j=i-2
            extreme=rows[j][2 if tilt>0 else 3]
            prev=seen.get(tilt)
            if prev and tilt*(extreme-prev[0])>0 and tilt*(cvd[j]-prev[1])<0:
                mark=min(r[3] for r in rows[j:i+1]) if tilt>0 else max(r[2] for r in rows[j:i+1])
                waiting[tilt]=(mark,i+8)
            seen[tilt]=(extreme,cvd[j])
        for tilt,(mark,expires) in tuple(waiting.items()):
            if i>expires:
                del waiting[tilt]
            elif i<expires and tilt*(mark-c)>0:
                est[32].append((at,s,-tilt))
                del waiting[tilt]

        prev_hour=at//HOUR*HOUR-HOUR
        # At the hourly rollover the full prior hour is available. The signal candle
        # must come after the selected profile window.
        if t<prev_hour+HOUR:
            prev_hour-=HOUR
        if prev_hour in bands:
            lo,hi=bands[prev_hour]
            if l<=lo<c<hi:
                est[39].append((at,s,1))
            elif h>=hi>c>lo:
                est[39].append((at,s,-1))

        if i>=6 and qty>=factor*median(active_flows[i-6:i]) and qty:
            past=rows[i-6:i]
            cap=max(r[2] for r in past)
            base=min(r[3] for r in past)
            wiggle=.25*m.atr.get(at,0)
            if signed/qty<-.2*factor and base<=l<=base+wiggle and c>o:
                est[40].append((at,s,1))
            elif signed/qty>.2*factor and cap-wiggle<=h<=cap and c<o:
                est[40].append((at,s,-1))
    return est

def market_making(tape,buckets,slip,width):
    fills=[]
    ambiguous=0
    i=0
    while i<len(tape.times)-1:
        t=tape.times[i]
        mid=(tape.bids[i]+tape.asks[i])/2
        bid=min(tape.bids[i],mid*(1-width/10_000))
        ask=max(tape.asks[i],mid*(1+width/10_000))
        filled=False
        for offset in range(2_000,22_000,2_000):
            buy_high,sell_low=buckets.get(t+offset,(None,None))
            a=buy_high is not None and buy_high>ask
            b=sell_low is not None and sell_low<bid
            if a and b:
                ambiguous+=1
                break
            if not (a or b):
                continue
            d=-1 if a else 1
            entry=ask if a else bid
            held=t+offset+2_000
            target=(bid if d<0 else ask)-d*.0003*mid
            close=None
            fee=.0002+(slip-1)*.0001
            for opening in range(held,held+60_000,2_000):
                buy_high,sell_low=buckets.get(opening,(None,None))
                if (d>0 and buy_high is not None and buy_high>target or
                        d<0 and sell_low is not None and sell_low<target):
                    finish=opening+2_000
                    close=target
                    break
            if close is None:
                j=bisect_left(tape.times,held+60_000)
                if j>=len(tape.times) or tape.times[j]>held+68_000:
                    i=bisect_left(tape.times,held+68_000)
                    filled=True
                    break
                finish=tape.times[j]
                close=(tape.bids[j] if d>0 else tape.asks[j])*(1-d*slip/10_000)
                close_fee=FEE
            else:
                close_fee=fee
            pnl=NOTIONAL/entry*(d*(close-entry)-fee*entry-close_fee*close)
            fills.append((finish,pnl,"close",(finish-held)/MINUTE))
            i=bisect_left(tape.times,finish+2_000)
            filled=True
            break
        if not filled:
            i=bisect_left(tape.times,t+22_000)
    return {**metrics(fills),"ambiguous_entry_buckets":ambiguous}

def study_liquidations():
    src=OUT/"liquidations-public.csv"
    if not src.is_file():
        return None
    a,b=utc("2026-08-01"),utc("2026-08-07")
    markets={s:Market(s,"aug-") for s in SYMBOLS}
    buckets=defaultdict(lambda: [0.,0.])
    with src.open(newline="",encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["exchange"]!="bybit" or row["symbol"] not in markets:
                continue
            t=int(row["ts_ms"])
            if a<=t<b:
                if row["event"] not in ("short_liquidated","long_liquidated"):
                    continue
                buckets[row["symbol"],t//(5*MINUTE)*(5*MINUTE)][row["event"]=="long_liquidated"]+=float(row["usd"])
    results={}
    for key,factor in SCALES.items():
        entries=[]
        for s,m in markets.items():
            for t,o,h,l,c,*_ in m.five:
                if not a+60*MINUTE<=t<b:
                    continue
                q,sold=buckets.get((s,t),(0,0))
                past=[sum(buckets.get((s,v),(0,0))) for v in range(t-12*5*MINUTE,t,5*MINUTE)]
                side=sign(q-sold)
                if q+sold>=factor*max(50_000,3*median(past)) and side*(c-o)>0:
                    entries.append((t+5*MINUTE,s,side))
        if not buckets:
            raise ValueError("Liquidation archive has no matching records")
        results[key]={f"{e}/{slip}":evaluate(sorted(entries),markets,e,slip,a,b) for e in EXITS for slip in (1,2)}
    return {"source":"Bybit events from ochinimus/crypto-liquidation-ticks","from":a,"until":b,
            "populated_5m_buckets":len(buckets),"results":results}

def main():
    markets={s:Market(s) for s in SYMBOLS}
    result={"days":{}}
    for d in LAST_DAYS:
        start=utc(f"2026-11-{d}")
        end=start+DAY
        flows={s:load(f"{s}-flow-{d}",required=False) for s in SYMBOLS}
        depths={s:load(f"{s}-depth-{d}",required=False) for s in SYMBOLS}
        if not all(flows.values()) or not all(depths.values()):
            continue
        tapes={s:Tape((t,s,bd,ak) for t,bd,ak,_ in depths[s]["quotes"] if start<=t<end) for s in SYMBOLS}
        tests={n:{} for n in (*RULES,46)}
        for name,factor in SCALES.items():
            entries=defaultdict(list)
            for s,m in markets.items():
                for n,rows in signals(m,flows[s],depths[s]["quotes"],start,factor).items():
                    entries[n].extend(rows)
            for n in RULES:
                tests[n][name]={f"{e}/{slip}":replay(entries[n],tapes,markets,start,end,e,slip)
                                for e in EXITS for slip in (1,2)}
        for s,tape in tapes.items():
            grid={t:(b,a) for t,b,a in flows[s]["ticks"]}
            tests[46][s]={f"{width}bp/{slip}":market_making(tape,grid,slip,width)
                          for width in (6,10,15) for slip in (1,2)}
        result["days"][str(d)]={"books":{s:{k:x for k,x in depths[s].items() if k!="quotes"}
                                         | {"quote_count":len(depths[s]["quotes"])} for s in SYMBOLS},
                                "trades":{s:flows[s]["trade_count"] for s in SYMBOLS},"results":tests}
        print("Microstructure day",d, {n:NAMES[n] for n in tests},flush=True)
    result["liquidations"]=study_liquidations()
    (ROOT/"microstructure.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
    print("Liquidation replay",bool(result["liquidations"]),flush=True)

if __name__=="__main__":
    main()
