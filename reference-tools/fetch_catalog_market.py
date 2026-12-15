"""Collect public market inputs for the isolated strategy catalog study."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import gzip
import json
from subprocess import CalledProcessError, run
from urllib.parse import urlencode

OUT = Path(__file__).resolve().parents[1] / "data/strategy-catalog/inputs"
DAY = 86_400_000
START = (date(2026, 9, 22) - date(1970, 1, 1)).days * DAY
END = (date(2026, 11, 24) - date(1970, 1, 1)).days * DAY
SYMBOLS = ("BTCUSDT", "ETHUSDT")

def api(endpoint, **query):
    request = "https://api.bybit.com/v5/market/" + endpoint + "?" + urlencode(query)
    result = json.loads(run(["curl","-fsS","--connect-timeout","5","--max-time","15",
                             "--retry","5","--retry-all-errors","--retry-delay","1",request],
                            check=True, capture_output=True).stdout)
    if result["retCode"]:
        raise ValueError(f"{endpoint}: {result['retCode']} {result['retMsg']}")
    return result["result"]

def write(name, rows):
    path = OUT / (name + ".json.gz")
    tmp = path.with_suffix(".part")
    with gzip.open(tmp, "wt", encoding="utf-8") as stream:
        json.dump(rows, stream, separators=(",",":"))
    tmp.replace(path)
    print(name, len(rows), flush=True)

def pages(pool, endpoint, market, symbol, interval, start=START, end=END):
    step = int(interval) * 60_000
    futures = [pool.submit(api, endpoint, category=market, symbol=symbol, interval=interval,
                           start=a, end=min(a+step*1000,end)-1, limit=1000)
               for a in range(start, end, 1000*step)]
    rows = {int(r[0]): [int(r[0]),*map(float,r[1:])] for f in futures for r in f.result()["list"]
            if start <= int(r[0]) < end}
    if market == "linear" and symbol in SYMBOLS and len(rows) != (end-start)//step:
        raise ValueError(f"Unexpected coverage {symbol} {endpoint} {len(rows)}")
    return [rows[t] for t in sorted(rows)]

def open_interest(symbol):
    rows, upper = {}, END-1
    while upper >= START:
        payload = api("open-interest",category="linear",symbol=symbol,intervalTime="15min",
                      startTime=START,endTime=upper,limit=200)
        page = payload["list"]
        if not page:
            break
        rows.update((int(r["timestamp"]),float(r["openInterest"])) for r in page)
        upper = min(int(r["timestamp"]) for r in page)-1
    return sorted(rows.items())

def funding(symbol, start=START, end=END):
    rows = []
    for lo in range(start, end, 30*DAY):
        data = api("funding/history",category="linear",symbol=symbol,
                   startTime=lo,endTime=min(lo+30*DAY,end)-1,limit=200)
        rows.extend([int(r["fundingRateTimestamp"]),float(r["fundingRate"])] for r in data["list"])
    return sorted(rows)

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    catalogs = [(sym+"-linear-1","kline","linear",sym,1) for sym in SYMBOLS]
    catalogs += [(sym+"-mark-60","mark-price-kline","linear",sym,60) for sym in SYMBOLS]
    catalogs += [(sym+"-spot-60","kline","spot",sym,60) for sym in SYMBOLS]
    catalogs.append(("BTCUSDT-expiry-60","kline","linear","BTCUSDT-25DEC26",60))
    with ThreadPoolExecutor(max_workers=10) as pool, ThreadPoolExecutor(max_workers=8) as coordinator:
        jobs = {coordinator.submit(pages,pool,*args):name for name,*args in catalogs
                if not (OUT/(name+".json.gz")).exists()}
        for func, label in ((open_interest,"oi"),(funding,"funding")):
            jobs.update({coordinator.submit(func,sym):sym+"-"+label for sym in SYMBOLS
                         if not (OUT/(sym+"-"+label+".json.gz")).exists()})
        from concurrent.futures import as_completed
        failures = []
        for task in as_completed(jobs):
            try:
                write(jobs[task],task.result())
            except (ValueError, OSError, KeyError, CalledProcessError) as exc:
                print(jobs[task], str(exc),flush=True)
                failures.append(jobs[task])
        if failures:
            raise SystemExit("Failing sources: "+", ".join(failures))

if __name__ == "__main__":
    main()
