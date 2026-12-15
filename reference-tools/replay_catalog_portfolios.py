"""Separate execution models for multi-leg carry, mean reversion, and grids."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
import json
from math import log
from statistics import mean
from catalog_signals import DAY, MINUTE, SCALES
from replay_catalog import FEE, HALF_SPREAD, NOTIONAL, PERIODS, ROOT, Market, load, metrics
from fetch_catalog_market import SYMBOLS, api, write

HOUR=60*MINUTE
SPOT_FEE=.001

def concurrent_bars(first,second):
    right={r[0]:r for r in second}
    return [(r[0],r,right[r[0]]) for r in first if r[0] in right]

def leg(p0,p1,stake,side,slip,fee):
    friction=HALF_SPREAD+slip/10_000
    entry=p0*(1+side*friction)
    exit=p1*(1-side*friction)
    size=stake/entry
    return size*(side*(exit-entry)-fee*(entry+exit)),size

def spot_futures(spot_in, spot_out, future_in, future_out, slip, *, delivered=False):
    friction=HALF_SPREAD+slip/10_000
    buy,sell=spot_in*(1+friction),spot_out*(1-friction)
    short=future_in*(1-friction)
    cover=future_out if delivered else future_out*(1+friction)
    qty=NOTIONAL/(buy+short)
    # Assume the taker fee also at settlement when the contract field is empty.
    net=qty*(sell-buy+short-cover-SPOT_FEE*(buy+sell)-FEE*(short+cover))
    return net,qty

def pairs(btc,eth,kind,start,end,factor,slip):
    aligned=concurrent_bars(load("BTCUSDT-mark-60"),load("ETHUSDT-mark-60"))
    px={m.symbol:{r[0]:r[1] for r in m.rows if not r[0]%HOUR} for m in (btc,eth)}
    returns=[]
    position=None
    history=72 if kind==41 else 48
    for i,(decision,a,b) in enumerate(aligned):
        at=decision+HOUR
        if i<history or not start<=at<end or not all(at in p for p in px.values()):
            continue
        past=aligned[i-history:i]
        x=[log(r[2][4]) for r in past]
        y=[log(r[1][4]) for r in past]
        avgx,avgy=mean(x),mean(y)
        variance=sum((v-avgx)**2 for v in x)
        beta=(sum((xx-avgx)*(yy-avgy) for xx,yy in zip(x,y))/variance
              if kind==41 and variance else 1.)
        if not .2<=beta<=4:
            if position is None:
                continue
            beta=position[4]
        if position is not None:
            beta=position[4]
        residual=[yy-beta*xx for xx,yy in zip(x,y)]
        avg=mean(residual)
        scale=mean((v-avg)**2 for v in residual)**.5
        if not scale:
            continue
        z=(log(a[4])-beta*log(b[4])-avg)/scale
        now_a,now_b=(px[s][at] for s in SYMBOLS)
        if position is None:
            if abs(z)>=2*factor:
                position=(at,now_a,now_b,-1 if z>0 else 1,beta)
            continue
        enter,p_a,p_b,side,beta=position
        if side*z>=-.25 or side*z<=-4. or at-enter>=48*HOUR:
            pairs_pnl, qty_a=leg(p_a,now_a,NOTIONAL/(1+beta),side,slip,FEE)
            b_pnl,qty_b=leg(p_b,now_b,NOTIONAL*beta/(1+beta),-side,slip,FEE)
            pnl=pairs_pnl+b_pnl-btc.funding_fee(enter,at,qty_a,side)-eth.funding_fee(enter,at,qty_b,-side)
            returns.append((at,pnl,"portfolio",(at-enter)/MINUTE))
            position=None
    if position is not None:
        enter,p_a,p_b,side,beta=position
        i,j=(bisect_left(m.times,end)-1 for m in (btc,eth))
        mark_a,qty_a=leg(p_a,btc.rows[i][4],NOTIONAL/(1+beta),side,slip,FEE)
        mark_b,qty_b=leg(p_b,eth.rows[j][4],NOTIONAL*beta/(1+beta),-side,slip,FEE)
        pnl=mark_a+mark_b-btc.funding_fee(enter,end,qty_a,side)-eth.funding_fee(enter,end,qty_b,-side)
        returns.append((end,pnl,"mark",(end-enter)/MINUTE))
    return metrics(returns)

def carry(symbol,perp,start,end,hours,slip):
    spot=load(symbol+"-spot-60")
    futures=[r for r in perp.rows if not r[0]%HOUR]
    common=concurrent_bars(spot,futures)
    funding_times=[t for t,_ in perp.funding]
    returns=[]
    position=None
    price_pair=None
    for at,spotbar,futurebar in common:
        if not start<=at<end:
            continue
        raw_s,raw_f=spotbar[1],futurebar[1]
        price_pair=at,raw_s,raw_f
        index=bisect_left(funding_times,at)-1
        current=perp.funding[index][1] if index>=0 else 0.
        if position is None:
            if current>0:
                position=(at,raw_s,raw_f)
            continue
        t,s,f=position
        if at-t>=hours*HOUR or current<0:
            net,qty=spot_futures(s,raw_s,f,raw_f,slip)
            funding=perp.funding_fee(t,at,qty,-1)
            returns.append((at,net-funding,"portfolio",(at-t)/MINUTE))
            position=None
    if position and price_pair:
        at,raw_s,raw_f=price_pair
        t,s,f=position
        net,qty=spot_futures(s,raw_s,f,raw_f,slip)
        funding=perp.funding_fee(t,at,qty,-1)
        returns.append((at,net-funding,"mark",(at-t)/MINUTE))
    return metrics(returns)

def dated_carry():
    ordered=("06NOV26","13NOV26","20NOV26")
    deliveries=load("dated-deliveries",required=False)
    if not deliveries:
        deliveries={symbol:api("delivery-price",category="linear",symbol="BTCUSDT-"+symbol)["list"][0]
                    for symbol in ordered}
        write("dated-deliveries",deliveries)
    spot=load("BTCUSDT-spot-60")
    spot_open={r[0]:r[1] for r in spot}
    series={}
    for hours in (24,48,96):
        series[str(hours)]={}
        for slip in (1,2):
            roundtrip=2*(FEE+SPOT_FEE+2*(HALF_SPREAD+slip/10_000))
            trades=[]
            diagnostics=[]
            for symbol in ordered:
                expiry=int(deliveries[symbol]["deliveryTime"])
                settlement=float(deliveries[symbol]["deliveryPrice"])
                aligned=concurrent_bars(spot,load("dated-"+symbol))
                values=[(t,s[1],f[1],f[1]/s[1]-1) for t,s,f in aligned if expiry-hours*HOUR<=t<expiry]
                assert len(values)==hours and expiry in spot_open
                proposed=next((row for row in values if row[3]>roundtrip),None)
                diagnostics.append({"contract":symbol,"best_basis_bps":round(max(r[3] for r in values)*10_000,3),
                                    "threshold_bps":round(roundtrip*10_000,3),"tested_hours":len(values)})
                if proposed:
                    t,buy,short,basis=proposed
                    pnl,_=spot_futures(buy,spot_open[expiry],short,settlement,slip,delivered=True)
                    trades.append((expiry,pnl,"settled",(expiry-t)/MINUTE))
                    diagnostics[-1].update(entry_at=t,net=pnl,basis_bps=round(basis*10_000,3))
            series[str(hours)][str(slip)]={**metrics(trades),"contracts":diagnostics}
    return series

def grid(m,start,end,width,slip):
    returns=[]
    state=None
    fee=.0002+(slip-1)*.0001
    last_day=None
    previous_close=None
    levels=[]
    ambiguous=0
    def settle(at,price,liquidity,reason):
        enter,entry,direction,_=state
        returns.append((at,NOTIONAL/entry*(direction*(price-entry)-fee*entry-liquidity*price),
                        reason,(at-enter)/MINUTE))
    for t,o,h,l,c,*_ in m.rows:
        if not start<=t<end:
            previous_close=c
            continue
        day=t//DAY
        if day!=last_day and previous_close:
            if state:
                settle(t,o*(1-state[2]*(HALF_SPREAD+slip/10_000)),FEE,"daily")
                state=None
            levels=[previous_close*(1+j*width/10_000) for j in range(-6,7)]
            last_day=day
        if levels and previous_close:
            if state:
                entered,entry,side,target=state
                if l<levels[0] and side>0 or h>levels[-1] and side<0:
                    trigger=levels[0] if side>0 else levels[-1]
                    raw=min(o,trigger) if side>0 else max(o,trigger)
                    settle(t+MINUTE,raw*(1-side*(HALF_SPREAD+slip/10_000)),FEE,"range_stop")
                    state=None
                elif side>0 and h>target or side<0 and l<target:
                    settle(t+MINUTE,target,fee,"grid")
                    state=None
            elif levels[0]<previous_close<levels[-1]:
                i=bisect_left(levels,previous_close)
                lower,upper=levels[i-1],levels[i]
                buy=l<lower
                sell=h>upper
                if buy and sell:
                    ambiguous+=1
                elif buy:
                    state=(t+MINUTE,lower,1,upper)
                elif sell:
                    state=(t+MINUTE,upper,-1,lower)
        previous_close=c
    if state and previous_close:
        settle(end,previous_close*(1-state[2]*(HALF_SPREAD+slip/10_000)),FEE,"mark")
    return {**metrics(returns),"ambiguous_entries":ambiguous}

def main():
    m={s:Market(s) for s in SYMBOLS}
    out=defaultdict(dict)
    for period,(start,end) in PERIODS.items():
        for slip in (1,2):
            for n in (41,42):
                out[n][f"{period}/{slip}"]={k:pairs(*m.values(),n,start,end,f,slip) for k,f in SCALES.items()}
            out[43][f"{period}/{slip}"]={s:{str(h):carry(s,m[s],start,end,h,slip) for h in (48,96,168)}
                                      for s in SYMBOLS}
            out[47][f"{period}/{slip}"]={s:{str(w):grid(m[s],start,end,w,slip) for w in (10,20,30)}
                                        for s in SYMBOLS}
        print("Portfolio replay",period,flush=True)
    out[44]={"delivery":dated_carry()}
    (ROOT/"portfolio.json").write_text(json.dumps(out,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
if __name__=="__main__":
    main()
