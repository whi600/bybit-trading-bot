"""Public quotes only. Observe simultaneous execution constraints for catalog rule 45."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import json
from time import monotonic, sleep, time_ns

from fetch_catalog_market import OUT, SYMBOLS

HOSTS={"Bybit":"api.bybit.com","Binance":"fapi.binance.com"}

def capture(venue,symbol,duration):
    conn=None
    expire=monotonic()+duration
    rows=[]
    errors=0
    while monotonic()<expire:
        if conn is None:
            conn=HTTPSConnection(HOSTS[venue],timeout=4)
        try:
            endpoint=(f"/v5/market/orderbook?category=linear&symbol={symbol}&limit=1" if venue=="Bybit" else
                      f"/fapi/v1/ticker/bookTicker?symbol={symbol}")
            conn.request("GET",endpoint)
            response=conn.getresponse()
            doc=json.loads(response.read())
            arrived=time_ns()//1_000_000
            if venue=="Bybit":
                data=doc["result"]
                t=int(data["cts"])
                (bid,bq),(ask,aq)=data["b"][0],data["a"][0]
            else:
                t=int(doc["time"])
                bid,bq,ask,aq=(doc[k] for k in ("bidPrice","bidQty","askPrice","askQty"))
            bid,bq,ask,aq=map(float,(bid,bq,ask,aq))
            if 0<bid<ask and min(bq,aq)>0 and -100<=arrived-t<=1200:
                rows.append([arrived,t,venue,bid,bq,ask,aq])
        except (OSError,KeyError,ValueError,IndexError):
            errors+=1
            conn.close()
            conn=None
        sleep(.5)
    if conn is not None:
        conn.close()
    return rows,errors

def summarize(rows):
    fees=.00055
    valid=0
    max_spread=None
    best_avail=None
    positive=0
    size_eligible=0
    checked=set()
    quotes={}
    for row in sorted(rows):
        arrived,t,venue,*_=row
        quotes[venue]=row
        if len(quotes)<2:
            continue
        a,b=quotes.values()
        key=(a[0],b[0])
        if key in checked or abs(a[1]-b[1])>300 or arrived-min(a[0],b[0])>800:
            continue
        checked.add(key)
        valid+=1
        for buy,sell in ((a,b),(b,a)):
            edge=(sell[3]-buy[5])/(.5*(sell[3]+buy[5]))*10_000
            max_spread=edge if max_spread is None else max(max_spread,edge)
            if min(buy[6],sell[4])*buy[5]<1000:
                continue
            size_eligible+=1
            # Four taker fills and one added b.p. of slippage per fill.
            expected=edge-4*(fees+0.0001)*10_000
            best_avail=expected if best_avail is None else max(best_avail,expected)
            positive+=expected>0
    return {"synchronized_snapshots":valid,"size_eligible_directions":size_eligible,
            "maximum_gross_edge_bps":max_spread,"maximum_edge_after_round_trip_cost_bps":best_avail,
            "screened_positive":positive}

def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("--seconds",type=int,default=160)
    args=parser.parse_args()
    if args.seconds<10:
        parser.error("Use at least 10 seconds")
    OUT.mkdir(parents=True,exist_ok=True)
    output={}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs={(s,v):pool.submit(capture,v,s,args.seconds) for s in SYMBOLS for v in HOSTS}
        for s in SYMBOLS:
            data=[(v,*jobs[s,v].result()) for v in HOSTS]
            rows=[row for _,tape,_ in data for row in tape]
            output[s]={**summarize(rows),"counts":{v:len(tape) for v,tape,e in data},
                       "errors":{v:e for v,tape,e in data},"quotes":sorted(rows)}
    path=OUT.parent/"cross-venue.json"
    path.write_text(json.dumps(output,indent=2,allow_nan=False)+"\n")
    print({s:{k:v for k,v in r.items() if k!="quotes"} for s,r in output.items()},flush=True)

if __name__=="__main__":
    main()
