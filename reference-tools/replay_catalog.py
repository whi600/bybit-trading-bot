"""Screen directional catalog strategies on public Bybit market history."""
from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
from functools import lru_cache
import gzip
import json
from pathlib import Path
from statistics import median

from catalog_signals import DAY, MINUTE, NAMES, SCALES, aggregate, build, intraminute, sign, trend15
from fetch_catalog_market import OUT, SYMBOLS

ROOT=OUT.parent
ORIGIN=date(1970,1,1)
CUTS=tuple((date.fromisoformat(t)-ORIGIN).days*DAY for t in
           ("2026-09-24","2026-10-24","2026-11-08","2026-11-24"))
PERIODS=dict(zip(("early","late_a","late_b"),zip(CUTS,CUTS[1:])))
EXITS=("5m","10m","20m","3:1")
FEE=.00055
HALF_SPREAD=.00005
NOTIONAL=1000

def load(name, required=True):
    path=OUT/(name+".json.gz")
    if not path.exists() and not required:
        return []
    with gzip.open(path,"rt",encoding="utf-8") as f:
        return json.load(f)

def metrics(values):
    net=peak=drawdown=0.
    complete=[t for t in values if t[2]!="mark"]
    for t in complete:
        net+=t[1]
        peak=max(peak,net)
        drawdown=max(drawdown,peak-net)
    gains=[t[1] for t in complete if t[1]>0]
    losses=[t[1] for t in complete if t[1]<0]
    wins=len(gains)
    return {"closed":len(complete),"wins":wins,"win_rate":wins/len(complete) if complete else None,
            "net":round(net,6),"net_marked":round(sum(t[1] for t in values),6),
            "open":len(values)-len(complete),"drawdown":round(drawdown,6),
            "average_win":round(sum(gains)/wins,6) if wins else None,
            "average_loss":round(sum(losses)/len(losses),6) if losses else None,
            "profit_factor":round(sum(gains)/-sum(losses),6) if losses else None,
            "median_minutes":round(median(t[3] for t in complete),3) if complete else None}

class Market:
    def __init__(self,symbol,prefix=""):
        self.symbol=symbol
        self.rows=load(prefix+symbol+"-linear-1")
        self.times=[r[0] for r in self.rows]
        if any(b-a!=MINUTE for a,b in zip(self.times,self.times[1:])):
            raise ValueError(f"Missing or duplicate minute in {symbol}")
        self.five=aggregate(self.rows,5)
        self.fifteen=trend15(aggregate(self.rows,15))
        self.oi=load(prefix+symbol+"-oi",required=False)
        self.funding=load(prefix+symbol+"-funding")
        marks={r[0]+60*MINUTE:r[4] for r in load(prefix+symbol+"-mark-60")}
        self.funding_times=[]
        self.funding_sums=[0.]
        for t,rate in self.funding:
            if t in marks:
                self.funding_times.append(t)
                self.funding_sums.append(self.funding_sums[-1]+rate*marks[t])
        self.atr={}
        old=self.rows[0][4]
        value=None
        for t,o,h,l,c,*_ in self.five:
            a=max(h-l,abs(h-old),abs(l-old))
            value=a if value is None else value+(a-value)/14
            self.atr[t+5*MINUTE]=value
            old=c
        self.block=30
        self.extrema=[(min(r[3] for r in self.rows[i:i+self.block]),
                       max(r[2] for r in self.rows[i:i+self.block]))
                      for i in range(0,len(self.rows),self.block)]

    def funding_fee(self,enter,exit,qty,side):
        l,r=bisect_right(self.funding_times,enter),bisect_right(self.funding_times,exit)
        return qty*side*(self.funding_sums[r]-self.funding_sums[l])

    @lru_cache(maxsize=200_000)
    def trade(self,at,direction,stop_id,slip,end):
        i=bisect_left(self.times,at)
        if i>=len(self.rows) or self.times[i]>=end or self.times[i]>at+MINUTE:
            return None
        t=self.times[i]
        cost=HALF_SPREAD+slip/10_000
        opening=self.rows[i][1]
        entry=opening*(1+direction*cost)
        qty=NOTIONAL/entry
        edge=bisect_left(self.times,end)
        def cash(exit_raw,finished,reason):
            exit=exit_raw*(1-direction*cost)
            net=qty*(direction*(exit-entry)-FEE*(entry+exit))-self.funding_fee(t,finished,qty,direction)
            return (finished,net,reason,(finished-t)/MINUTE)
        if stop_id!="3:1":
            due=t+int(stop_id[:-1])*MINUTE
            pos=bisect_left(self.times,due)
            if pos<edge:
                return cash(self.rows[pos][1],self.times[pos],"time")
            return cash(self.rows[edge-1][4],end,"mark")
        atr=self.atr.get(at//(5*MINUTE)*(5*MINUTE),0)
        stop=opening-direction*max(opening*.0025,atr)
        stop_fill=stop*(1-direction*cost)
        planned_loss=qty*(direction*(entry-stop_fill)+FEE*(entry+stop_fill))
        if planned_loss>20:
            return None
        target_fill=(entry*(1+direction*FEE)+direction*3*planned_loss/qty)/(1-direction*FEE)
        target=target_fill/(1-direction*cost)
        low,high=sorted((stop,target))
        j=i
        while j<edge:
            block=j//self.block
            finish=min((block+1)*self.block,edge)
            bottom,top=self.extrema[block]
            if bottom<=low or top>=high:
                for k in range(j,finish):
                    tick,o,h,l,*_=self.rows[k]
                    if l<=stop if direction>0 else h>=stop:
                        raw=min(stop,o) if direction>0 else max(stop,o)
                        return cash(raw,tick+MINUTE,"SL")
                    if h>=target if direction>0 else l<=target:
                        return cash(target,tick+MINUTE,"TP")
            j=finish
        return cash(self.rows[edge-1][4],end,"mark")

def aligned_lead_lag(markets,factor):
    """Fit lagged BTC-to-ETH relation on past non-overlapping 5m returns."""
    a,b=(m.five for m in markets)
    out=[]
    if [x[0] for x in a]!=[x[0] for x in b]:
        raise ValueError("BTC and ETH five-minute coverage mismatch")
    x=[0]+[r[4]/p[4]-1 for p,r in zip(a,a[1:])]
    y=[0]+[r[4]/p[4]-1 for p,r in zip(b,b[1:])]
    win=144
    sx=sy=sxx=syy=sxy=0.
    for i in range(1,len(a)):
        u,v=x[i-1],y[i]
        sx+=u; sy+=v; sxx+=u*u; syy+=v*v; sxy+=u*v
        if i>win:
            u,v=x[i-win-1],y[i-win]
            sx-=u; sy-=v; sxx-=u*u; syy-=v*v; sxy-=u*v
        if i<win:
            continue
        cov=sxy-sx*sy/win
        vx=sxx-sx*sx/win
        vy=syy-sy*sy/win
        if vx>0 and vy>0 and cov/(vx*vy)**.5>=.10*factor:
            forecast=cov/vx*(x[i]-sx/win)+sy/win
            if abs(forecast)>.0005*factor and sign(forecast)*y[i]<.5*abs(x[i]):
                out.append((a[i][0]+5*MINUTE,sign(forecast)))
    return out

def book_of_signals(markets):
    registry=defaultdict(dict)
    for scenario,factor in SCALES.items():
        book=defaultdict(list)
        for m in markets:
            made,_=build(m.five,factor,m.fifteen,m.oi)
            one=intraminute(m.rows,(round(9*factor),round(21*factor)),m.fifteen)
            for data in (made,one):
                for n,rows in data.items():
                    book[n].extend((t,m.symbol,d) for t,d in rows)
        book[49]=[(t,markets[1].symbol,d) for t,d in aligned_lead_lag(markets,factor)]
        for n,rows in book.items():
            registry[n][scenario]=sorted(set(rows))
        print("Signals",scenario,"variants",len(book),flush=True)
    return registry

def evaluate(signals,markets,exit_type,slip,start,end):
    ready=start
    result=[]
    for t,s,d in signals:
        if not start<=t<end or t<ready:
            continue
        hit=markets[s].trade(t,d,exit_type,slip,end)
        if hit is not None:
            ready=hit[0]
            result.append(hit)
    return metrics(result)

def run_directional(markets):
    indexed={m.symbol:m for m in markets}
    all_rows={}
    chosen={}
    for n,scenario in sorted(book_of_signals(markets).items()):
        outcomes={}
        dedup=set()
        for param,signals in scenario.items():
            key=tuple(signals)
            if key in dedup:
                continue
            dedup.add(key)
            for exit_type in EXITS:
                outcome={tag:{str(s):evaluate(signals,indexed,exit_type,s,a,b) for s in (1,2)}
                         for tag,(a,b) in PERIODS.items()}
                outcomes[param+"/"+exit_type]=outcome
        if not outcomes:
            continue
        all_rows[str(n)]=outcomes
        eligible=[k for k,x in outcomes.items() if min(x["early"][s]["closed"] for s in ("1","2"))>=30]
        if eligible:
            chosen[str(n)]=max(eligible,key=lambda k:(min(outcomes[k]["early"][s]["net_marked"]
                                                         for s in ("1","2")),k))
        print(n,NAMES[n],len(outcomes),chosen.get(str(n)),flush=True)
    return all_rows,chosen

def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=ROOT/"directional.json")
    args=parser.parse_args()
    markets=[Market(s) for s in SYMBOLS]
    results,choices=run_directional(markets)
    value={"names":NAMES,"periods":PERIODS,"market_candles":{m.symbol:len(m.rows) for m in markets},
           "assumptions":{"notional":NOTIONAL,"fee_bps_side":5.5,"assumed_spread_bps":1,
                          "slippage_bps_side":[1,2],"stop_before_target_on_same_bar":True},
           "results":results,"chosen_by_early_only":choices}
    args.output.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
if __name__=="__main__":
    main()
