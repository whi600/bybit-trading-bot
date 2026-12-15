"""Aggregate timestamped public Bybit trades and reconstruct executable quote snapshots."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from zipfile import ZipFile
import gzip
import json

from fetch_catalog_market import OUT, SYMBOLS, write

STEP=2000
MINUTE=60_000
HOUR=60*MINUTE

def trade_archive(path):
    minute=defaultdict(lambda: [0.,0.])
    per_second={}
    profile=defaultdict(lambda: defaultdict(float))
    width=25. if path.name.startswith("BTC") else 1.
    first=last=None
    count=0
    with gzip.open(path,"rb") as f:
        headers=f.readline().decode().strip().split(",")
        if headers[:5]!=["timestamp","symbol","side","size","price"]:
            raise ValueError(f"Unexpected columns: {path}")
        for line in f:
            ts,symbol,side,size,price,*_=line.split(b",",5)
            ms=int(float(ts)*1000)
            px,qty=float(price),float(size)
            if side not in (b"Buy",b"Sell"):
                raise ValueError(f"Unexpected taker side: {path}")
            buy=side==b"Buy"
            total=minute[ms//MINUTE*MINUTE]
            total[0]+=qty if buy else -qty
            total[1]+=qty
            seconds=per_second.setdefault(ms//STEP*STEP,[None,None])
            if buy:
                seconds[0]=max(px,seconds[0] or px)
            else:
                seconds[1]=min(px,seconds[1] or px)
            profile[ms//HOUR*HOUR][int(px/width)]+=qty
            first=ms if first is None else min(first,ms)
            last=ms if last is None else max(last,ms)
            count+=1
    def band(values):
        lo=hi=max(values,key=values.get)
        total=values[lo]
        required=.7*sum(values.values())
        bottom,top=min(values),max(values)
        while total<required and (lo>bottom or hi<top):
            below=values.get(lo-1,0) if lo>bottom else -1
            above=values.get(hi+1,0) if hi<top else -1
            if below>above:
                lo-=1
                total+=below
            else:
                hi+=1
                total+=above
        return [lo*width,(hi+1)*width]
    result={"first":first,"last":last,"trade_count":count,
            "minute":[[t,*n] for t,n in sorted(minute.items())],
            "ticks":[[t,*n] for t,n in sorted(per_second.items())],
            "bands":[[t,*band(v)] for t,v in sorted(profile.items())]}
    return result

def update(levels,best,changes,bids):
    reconsider=False
    for p,q in changes:
        px,qty=float(p),float(q)
        if qty:
            levels[px]=qty
            if best is None or (px>best if bids else px<best):
                best=px
        else:
            levels.pop(px,None)
            reconsider|=px==best
    if reconsider:
        best=(max(levels) if bids else min(levels)) if levels else None
    return best

def book_archive(path):
    bid,ask={},{}
    best_bid=best_ask=None
    grid=None
    previous=0
    previous_seq=None
    snapshots=out_of_order=count=0
    result=[]
    with ZipFile(path) as z, z.open(z.namelist()[0]) as stream:
        for line in stream:
            raw=json.loads(line)
            ts=int(raw["ts"])
            data=raw["data"]
            seq=int(data["seq"])
            if ts<previous or (raw["type"]!="snapshot" and previous_seq is not None and seq<previous_seq):
                out_of_order+=1
                continue
            grid=grid if grid is not None else (ts+STEP-1)//STEP*STEP
            while grid<ts:
                if best_bid and best_ask and best_bid<best_ask and grid-previous<=8_000:
                    mid=(best_bid+best_ask)/2
                    buy=sum(v for p,v in bid.items() if p>=mid*.9995)
                    sell=sum(v for p,v in ask.items() if p<=mid*1.0005)
                    if buy+sell:
                        result.append([grid,best_bid,best_ask,(buy-sell)/(buy+sell)])
                grid+=STEP
            if raw["type"]=="snapshot":
                bid.clear()
                ask.clear()
                best_bid=best_ask=None
                snapshots+=1
            if snapshots:
                best_bid=update(bid,best_bid,data["b"],True)
                best_ask=update(ask,best_ask,data["a"],False)
                previous,previous_seq=ts,seq
                count+=1
    if not snapshots or not result:
        raise ValueError(f"No usable book for {path}")
    return {"snapshots":snapshots,"out_of_order":out_of_order,"updates":count,"quotes":result}

def process(task):
    kind,symbol,day=task
    name=f"{symbol}-{kind}-{day}"
    if (OUT/(name+".json.gz")).is_file():
        return
    source=OUT/(f"{symbol}-trades-{day}.csv.gz" if kind=="flow" else f"{symbol}-book-{day}.zip")
    if not source.exists():
        print(source.name,"unavailable",flush=True)
        return
    value=trade_archive(source) if kind=="flow" else book_archive(source)
    write(name,value)
    print(name, value.get("trade_count",len(value.get("quotes",[]))), flush=True)

if __name__=="__main__":
    with ProcessPoolExecutor(max_workers=4) as pool:
        list(pool.map(process,[(kind,symbol,day) for day in (23,20) for symbol in SYMBOLS
                               for kind in ("flow","depth")]))
