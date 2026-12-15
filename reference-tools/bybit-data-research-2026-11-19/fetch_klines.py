#!/usr/bin/env python3
"""Fetch finalized historical 1m Bybit linear candles to SQLite (no API key).
Use on a computer with Internet access. Historical data may be subject to regional/API restrictions.
Example: python fetch_klines.py --start 2026-10-01 --end 2026-11-01 --db bybit_research.sqlite
"""
import argparse
from datetime import date, datetime, timezone
import json
import sqlite3
import time
from urllib import parse, request, error
from pathlib import Path

BASE = "https://api.bybit.com/v5/market/kline"
STEP = 60_000
MAX_BARS = 1000

def day_ms(s):
    return int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)

def retrieve(symbol, a, b, retries=5):
    params = parse.urlencode({"category":"linear", "symbol":symbol, "interval":"1", "start":a,
                               "end":b-1, "limit":MAX_BARS})
    url = BASE + "?" + params
    for attempt in range(retries):
        try:
            req = request.Request(url, headers={"User-Agent":"AITradingResearch/0.1 (personal research)"})
            with request.urlopen(req, timeout=30) as resp:
                body = json.load(resp)
            if body.get("retCode") != 0:
                raise RuntimeError(f"Bybit API retCode={body.get('retCode')}: {body.get('retMsg')}")
            return body["result"].get("list", [])
        except (error.URLError, TimeoutError, json.JSONDecodeError, RuntimeError) as exc:
            if attempt == retries-1:
                raise RuntimeError(f"Error for {symbol}, window={a}-{b}: {exc}") from exc
            time.sleep(min(30, 2 ** attempt))

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--start',required=True,help='UTC YYYY-MM-DD inclusive')
    p.add_argument('--end',required=True,help='UTC YYYY-MM-DD exclusive')
    p.add_argument('--db',default='bybit_research.sqlite')
    p.add_argument('--symbols',nargs='+',choices=('BTCUSDT','ETHUSDT'),default=['BTCUSDT','ETHUSDT'])
    p.add_argument('--delay',type=float,default=0.25,help='seconds between queries')
    args=p.parse_args()
    start,end=day_ms(args.start),day_ms(args.end)
    now_ms=int(time.time()*1000)
    current_open_ms=now_ms//STEP*STEP
    if end <= start: p.error('--end must be later than --start')
    if start >= current_open_ms: p.error('start is in the future')
    end=min(end,current_open_ms)
    schema=(Path(__file__).parent/'schema.sql').read_text(encoding='utf-8')
    with sqlite3.connect(args.db) as db:
        db.executescript(schema)
        for symbol in args.symbols:
            count=0; cursor=start
            while cursor < end:
                nxt=min(end,cursor+MAX_BARS*STEP)
                rows=retrieve(symbol,cursor,nxt)
                cleaned=[]
                for r in rows:
                    t=int(r[0])
                    if not (cursor <= t < nxt and t < current_open_ms): continue
                    values=[float(z) for z in r[1:7]]
                    if len(values)!=6: raise ValueError('Unexpected candle response')
                    o,h,l,c,v,turnover=values
                    if not (0 < l <= min(o,c) <= max(o,c) <= h and v >= 0 and turnover >= 0):
                        raise ValueError(f'Invalid candle at {symbol} {t}: {values}')
                    cleaned.append(('bybit','linear',symbol,t,*values,int(time.time()*1000),BASE))
                db.executemany('''INSERT OR REPLACE INTO candles_1m
                    (venue,market,symbol,open_time_ms,open_price,high_price,low_price,close_price,
                     volume_base,turnover_quote,ingested_at_ms,source)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', cleaned)
                db.commit()
                count+=len(cleaned)
                print(f'{symbol} UTC {datetime.fromtimestamp(cursor/1000,timezone.utc).date()}..'
                      f'{datetime.fromtimestamp((nxt-1)/1000,timezone.utc).date()}: {len(cleaned)} bars')
                cursor=nxt
                if cursor<end: time.sleep(args.delay)
            print(f'{symbol}: received {count} records (duplicates replaced); check gaps')
            missing=db.execute('''SELECT count(*) FROM (SELECT open_time_ms - LAG(open_time_ms) OVER (
                 ORDER BY open_time_ms) AS delta FROM candles_1m WHERE symbol=? AND
                 open_time_ms>=? AND open_time_ms<?) WHERE delta > 60000''',(symbol,start,end)).fetchone()[0]
            print(f'  gaps within downloaded range (>1 minute): {missing}')
    print('Done. Stored final candles only, excluding the current incomplete minute.')

if __name__=='__main__': main()
