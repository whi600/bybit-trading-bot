#!/usr/bin/env python3
"""Build a RESEARCH-ONLY 5-minute classification baseline from 1m Bybit candles.
IMPORTANT: labels use idealized close-to-close pricing, NOT executable order-book fills.
Do not treat printed net returns as achievable PnL, or as valid backtest of SL/TP/manual entry.
"""
import argparse
from datetime import datetime, timezone
import csv
import math
import sqlite3
from statistics import pstdev

def day_ms(s):
    return int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()*1000)

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--db',default='bybit_research.sqlite')
    p.add_argument('--out',default='samples_5min.csv')
    p.add_argument('--symbol',choices=['BTCUSDT','ETHUSDT'],required=True)
    p.add_argument('--taker-fee',type=float,default=0.00055,help='per side 0.055%% default *illustrative*')
    p.add_argument('--slippage-bps',type=float,default=2.0,help='per side, stress assumption')
    p.add_argument('--extra-edge-bps',type=float,default=0.0,help='extra conservative label buffer')
    p.add_argument('--train-end',default='2025-01-01',help='exclusive UTC boundary')
    p.add_argument('--val-end',default='2026-01-01',help='exclusive UTC boundary')
    args=p.parse_args()
    with sqlite3.connect(args.db) as db:
        rows=db.execute('''SELECT open_time_ms,open_price,high_price,low_price,close_price,volume_base,
            turnover_quote FROM candles_1m WHERE venue='bybit' AND market='linear' AND symbol=?
            ORDER BY open_time_ms''',(args.symbol,)).fetchall()
    if len(rows)<50: raise SystemExit('Need at least 50 continuous one-minute candles')
    index={int(r[0]):i for i,r in enumerate(rows)}
    fee = 2 * (args.taker_fee + args.slippage_bps / 10000)
    extra = args.extra_edge_bps / 10000
    train_end,val_end=day_ms(args.train_end),day_ms(args.val_end)
    if val_end <= train_end: p.error('--val-end must follow --train-end')
    cols=['symbol','decision_time_ms','horizon_sec','split','close_ideal','future_close_ideal',
          'ret_1m','ret_3m','ret_5m','ret_15m','range_1m','rvol_20','volatility_20',
          'close_vs_sma_20','gross_return_long','net_return_long_ideal','net_return_short_ideal',
          'cost_rate_assumed','label_ideal','leverage_fixed','label_quality']
    n=0; invalid=0
    with open(args.out,'w',newline='',encoding='utf-8') as f:
        out=csv.DictWriter(f,fieldnames=cols); out.writeheader()
        for i in range(20,len(rows)-5):
            # Strict continuity: 20 preceding complete minutes and all 5 future minutes.
            window=rows[i-20:i+6]
            if any(window[j+1][0]-window[j][0]!=60000 for j in range(len(window)-1)):
                invalid+=1; continue
            t=int(rows[i][0])+60_000  # feature availability at candle close
            exit_t=t+5*60_000
            close=float(rows[i][4]); future=float(rows[i+5][4])
            if min(close,future)<=0: continue
            recent=[float(r[4]) for r in rows[i-19:i+1]]
            prior=[float(r[4]) for r in rows[i-20:i]]
            log_returns=[math.log(recent[k]/prior[k]) for k in range(20)]
            vol_i=float(rows[i][5]); vols=[float(r[5]) for r in rows[i-20:i]]
            avgvol=sum(vols)/20
            cost=fee
            long_gross=future/close-1
            short_gross=1-future/close
            long_net=long_gross-cost
            short_net=short_gross-cost
            label=('LONG' if long_net>max(short_net,extra) else 'SHORT' if short_net>max(long_net,extra) else 'WAIT')
            if exit_t <= train_end: split='train'
            elif t >= train_end and exit_t <= val_end: split='validation'
            elif t >= val_end: split='test'
            else: continue # Purge examples crossing split boundaries.
            out.writerow({'symbol':args.symbol,'decision_time_ms':t,'horizon_sec':300,
                 'split':split,'close_ideal':close,'future_close_ideal':future,
                 'ret_1m':close/float(rows[i-1][4])-1,
                 'ret_3m':close/float(rows[i-3][4])-1,
                 'ret_5m':close/float(rows[i-5][4])-1,
                 'ret_15m':close/float(rows[i-15][4])-1,
                 'range_1m':(float(rows[i][2])-float(rows[i][3]))/close,
                 'rvol_20':(vol_i/avgvol if avgvol>0 else ''),
                 'volatility_20':pstdev(log_returns),
                 'close_vs_sma_20':close/(sum(recent)/20)-1,
                 'gross_return_long':long_gross,'net_return_long_ideal':long_net,
                 'net_return_short_ideal':short_net,'cost_rate_assumed':cost,
                 'label_ideal':label,'leverage_fixed':5,'label_quality':'BAR_CLOSE_PROXY_NOT_EXECUTABLE'})
            n+=1
    print(f'Samples written: {n}; skipped non-continuous windows: {invalid}')
    print('WARNING: five-minute prices/labels use an idealized last-trade close, not actual fill.')
    print('WARNING: 5x leverage does not increase forecasting skill; risk limits not simulated.')

if __name__=='__main__': main()
