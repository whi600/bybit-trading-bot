#!/usr/bin/env python3
"""Download daily Bybit historical USDT perpetual trade CSV.GZ archives.
No API key. One file per symbol/UTC day. Streams to disk; checks gzip integrity.
Example: python fetch_trade_archives.py --start 2026-11-16 --end 2026-11-19
"""
import argparse
from datetime import datetime, date, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import os
import time
from urllib import request, error

BASE='https://public.bybit.com/trading'

def get_day(s): return datetime.strptime(s,'%Y-%m-%d').date()

def download(url,dest,timeout=180):
    tmp=dest.with_suffix(dest.suffix+'.tmp')
    h=hashlib.sha256(); size=0
    try:
        req=request.Request(url,headers={'User-Agent':'AITradingResearch/0.1'})
        with request.urlopen(req,timeout=timeout) as resp,open(tmp,'wb') as f:
            while True:
                chunk=resp.read(1024*1024)
                if not chunk: break
                f.write(chunk); h.update(chunk); size+=len(chunk)
        # Validate full gzip checksum without materializing rows in RAM.
        with gzip.open(tmp,'rb') as f:
            header=f.readline().decode('utf-8-sig',errors='replace').strip()
            if 'timestamp' not in header.lower():
                raise ValueError(f'Unknown CSV header: {header[:120]}')
            while f.read(1024*1024): pass
        os.replace(tmp,dest)
        return {'bytes':size,'sha256':h.hexdigest(),'csv_header':header}
    finally:
        if tmp.exists(): tmp.unlink()

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--start',required=True,help='UTC day inclusive')
    p.add_argument('--end',required=True,help='UTC day exclusive')
    p.add_argument('--symbols',choices=['BTCUSDT','ETHUSDT'],nargs='+',default=['BTCUSDT','ETHUSDT'])
    p.add_argument('--out-dir',default='raw_trades')
    p.add_argument('--max-files',type=int,default=10,help='safety cap; increase consciously')
    p.add_argument('--delay',type=float,default=1.0)
    args=p.parse_args()
    a,b=get_day(args.start),get_day(args.end)
    if b <= a: p.error('end must be later than start')
    if b > datetime.now(timezone.utc).date():
        p.error('only finished UTC days may be downloaded')
    days=(b-a).days
    if days*len(args.symbols)>args.max_files: p.error('range exceeds --max-files; increase it explicitly')
    base=Path(args.out_dir); base.mkdir(parents=True,exist_ok=True)
    manifest=base/'manifest.jsonl'
    errors=[]
    for symbol in args.symbols:
        folder=base/symbol;folder.mkdir(parents=True,exist_ok=True)
        for i in range(days):
            day=a+timedelta(days=i)
            name=f'{symbol}{day.isoformat()}.csv.gz'
            url=f'{BASE}/{symbol}/{name}'
            dest=folder/name
            if dest.exists():
                print('EXISTS',dest,'(not re-verified)');continue
            print('DOWNLOAD',url)
            try:
                result=download(url,dest)
                entry={'symbol':symbol,'date':day.isoformat(),'url':url,'path':str(dest),
                       'downloaded_at_utc':datetime.now(timezone.utc).isoformat(),**result}
                with manifest.open('a',encoding='utf-8') as mf:
                    mf.write(json.dumps(entry,ensure_ascii=False)+'\n')
                print('OK',result['bytes'],'bytes, SHA256',result['sha256'][:16]+'...')
            except (error.HTTPError,error.URLError,TimeoutError,OSError,ValueError) as exc:
                errors.append((url,str(exc))); print('ERROR',url,exc)
            time.sleep(max(0,args.delay))
    if errors: raise SystemExit(f'{len(errors)} download(s) failed, see output')
    print('Complete. Keep raw archives immutable; convert copies to Parquet later.')
if __name__=='__main__': main()
