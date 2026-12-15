"""Causal signal implementations for the futures strategy catalog."""
from bisect import bisect_right
from collections import defaultdict, deque
from math import log
from statistics import mean, median, pstdev

MINUTE = 60_000
DAY = 1_440 * MINUTE
SCALES = {"document": 1., "relaxed": .8, "strict": 1.25}
NAMES = (
    "", "EMA 12/26", "EMA 9/21", "EMA 50/200", "MACD Crossover", "Supertrend", "ADX Trend",
    "Heikin Ashi", "Triple EMA", "Trend Pullback", "Multi-Timeframe", "Range Breakout",
    "Opening Range Breakout", "Donchian Breakout", "Bollinger Breakout", "ATR Breakout",
    "Keltner Breakout", "Volume Breakout", "Breakout Retest", "Volatility Squeeze",
    "Fractal Breakout", "RSI Reversal", "RSI Divergence", "MACD Divergence", "Bollinger Reversion",
    "VWAP Reversion", "Stochastic Reversal", "Z-Score Reversion", "False Breakout", "Volume Climax",
    "Fibonacci Retracement", "Order Book Imbalance", "CVD Divergence", "Volume Spike",
    "Liquidity Sweep", "Fair Value Gap", "Order Block", "Open Interest", "Liquidation Cascade",
    "Volume Profile", "Absorption", "Statistical Arbitrage", "Pairs Trading", "Funding Rate Arbitrage",
    "Cash and Carry", "Cross-Exchange Arbitrage", "Market Making", "Grid Trading", "Momentum",
    "Lead-Lag", "Regime Switching", "Откат с фильтром 15 минут",
    "Прошлый откат EMA 9/21 с фильтром амплитуды", "Прошлый откат и тренд 15 минут"
)

def aggregate(rows, minutes):
    step = minutes * MINUTE
    groups = defaultdict(list)
    for r in rows:
        groups[r[0] // step * step].append(r)
    return [[t, v[0][1], max(x[2] for x in v), min(x[3] for x in v), v[-1][4],
             sum(x[5] for x in v), sum(x[6] for x in v)]
            for t, v in sorted(groups.items()) if len(v) == minutes and v[0][0] == t]

def sign(x):
    return (x > 0) - (x < 0)

def crossing(a, b, level=0):
    return 1 if a <= level < b else -1 if a >= level > b else 0

def ema(x, old, n):
    return x if old is None else old + 2 / (n+1) * (x-old)

def rma(x, old, n):
    return x if old is None else old + (x-old) / n

def pivots(rows, i):
    j=i-2
    if j<2:
        return ()
    middle=rows[j]
    other=rows[j-2:j]+rows[j+1:i+1]
    low=all(middle[3]<r[3] for r in other)
    high=all(middle[2]>r[2] for r in other)
    return ((-1,) if low else ()) + ((1,) if high else ())

def trend15(rows):
    fast=slow=None
    series={}
    for t,*_,c,volume,turnover in rows:
        fast,slow=ema(c,fast,20),ema(c,slow,50)
        series[t+15*MINUTE]=sign(fast-slow)
    return series

def intraminute(rows, scales, for_directions):
    result=defaultdict(list)
    fast=slow=None
    for i,(t,o,h,l,c,v,q) in enumerate(rows):
        previous=(fast-slow) if slow is not None else 0
        fast,slow=ema(c,fast,scales[0]),ema(c,slow,scales[1])
        if i<max(scales)*3:
            continue
        at=t+MINUTE
        if s:=crossing(previous,fast-slow):
            result[2].append((at,s))
        length=max(5,int(scales[1]/2))
        past=rows[i-length:i]
        top,bot=max(r[2] for r in past),min(r[3] for r in past)
        direction=for_directions.get(at//(15*MINUTE)*(15*MINUTE),0)
        if direction>0 and c>top or direction<0 and c<bot:
            result[10].append((at,direction))
    return result

def build(rows, factor, direction15, interest):
    out=defaultdict(list)
    mids={}
    prev=None
    lengths=(9,12,20,21,26,50,200)
    averages=dict.fromkeys(lengths)
    bands=(None,None,0)
    gains=losses=tr=tr10=tr20=plus=minus=adx=macds=None
    last_macd=0
    last_rs=50
    last_dmi=last_stack=0
    last_k=last_d=50
    last_z=last_vwapz=0
    last_bb_width=0
    was_squeezed=False
    volatility=deque(maxlen=100)
    true_ranges=deque(maxlen=15)
    ks=deque(maxlen=3)
    ha=(None,None,0,0,0)
    swing={-1:deque(maxlen=40),1:deque(maxlen=40)}
    prior_day=None
    vol_cum=pv_cum=p2v_cum=0
    openings={}
    pending={}
    zones={}
    oscillator={}
    lookback=max(10,round(20*factor))
    oi_times=[x[0] for x in interest]
    for i,bar in enumerate(rows):
        t,o,h,l,c,v,q=bar
        at=t+5*MINUTE
        previous=prev or bar
        prev=bar
        pc=previous[4]
        old=averages.copy()
        prior_tr=tr
        true_range=max(h-l,abs(h-pc),abs(l-pc))
        true_ranges.append(true_range)
        tr,tr10,tr20=rma(true_range,tr,14),rma(true_range,tr10,10),rma(true_range,tr20,20)
        up,down=h-previous[2],previous[3]-l
        plus=rma(up if up>max(0,down) else 0,plus,14)
        minus=rma(down if down>max(0,up) else 0,minus,14)
        di=(plus-minus)/tr if tr else 0
        adx=rma(100*abs(plus-minus)/(plus+minus) if plus+minus else 0,adx,14)
        gain,loss=max(c-pc,0),max(pc-c,0)
        gains,losses=rma(gain,gains,14),rma(loss,losses,14)
        rsi=100*gains/(gains+losses) if gains+losses else 50
        for n in averages:
            averages[n]=ema(c,averages[n],n)
        e9,e12,e20,e21,e26,e50,e200=(averages[n] for n in lengths)
        macd=e12-e26
        macds=ema(macd,macds,9)
        gap=macd-macds
        oscillator[i]=(rsi,macd)
        u0,b0,d0=bands
        upper=(h+l)/2+3*factor*tr10
        lower=(h+l)/2-3*factor*tr10
        if u0 is not None and not (upper<u0 or pc>u0):
            upper=u0
        if b0 is not None and not (lower>b0 or pc<b0):
            lower=b0
        super_dir=1 if d0<=0 and c>upper else -1 if d0>=0 and c<lower else d0 or (-1 if c<o else 1)
        bands=upper,lower,super_dir
        hao,hac,ha_dir,streak,seed=ha
        ho=(o+c)/2 if hao is None else (hao+hac)/2
        hc=(o+h+l+c)/4
        hs=sign(hc-ho)
        shadow=(l>=ho if hs>0 else h<=ho)
        old_streak=streak
        streak=(streak+1 if hs==ha_dir else 1) if shadow else 0
        seed=seed if hs==ha_dir else i
        ha=ho,hc,hs,streak,seed
        stack=1 if e9>e21>e50 else -1 if e9<e21<e50 else 0
        tp=q/v if v else (h+l+c)/3
        if t//DAY!=prior_day:
            prior_day=t//DAY
            vol_cum=pv_cum=p2v_cum=0
            last_vwapz=0
            openings={}
        vol_cum+=v
        pv_cum+=tp*v
        p2v_cum+=tp*tp*v
        vwap=pv_cum/vol_cum if vol_cum else c
        sigma=(max(0,p2v_cum/vol_cum-vwap*vwap))**.5 if vol_cum else 0
        vwz=(c-vwap)/sigma if sigma else 0

        for side in pivots(rows,i):
            j=i-2
            extreme=rows[j][2 if side>0 else 3]
            old_pivot=swing[side][-1] if swing[side] else None
            swing[side].append((j,extreme,*oscillator[j]))
            if old_pivot and 3<=j-old_pivot[0]<=40 and side*(extreme-old_pivot[1])>0:
                for ident,cur,previous_indicator in ((22,oscillator[j][0],old_pivot[2]),(23,oscillator[j][1],old_pivot[3])):
                    if side*(cur-previous_indicator)<0:
                        left=rows[j:i+1]
                        confirm=max(r[2] for r in left) if side<0 else min(r[3] for r in left)
                        pending[ident]=(-side,confirm,i+10)
        if i<max(40,lookback+3) or tr<=0:
            last_macd,last_rs,last_dmi,last_stack,last_vwapz=gap,rsi,di,stack,vwz
            continue
        past=rows[i-lookback:i]
        ceiling,floor=max(r[2] for r in past),min(r[3] for r in past)
        support=-1 if c<floor else 1 if c>ceiling else 0
        prior_close=[r[4] for r in rows[i-30:i]]
        avg=mean(prior_close[-20:])
        sd=pstdev(prior_close[-20:])
        z=(c-avg)/sd if sd else 0
        rng=rows[i-13:i+1]
        max14,min14=max(r[2] for r in rng),min(r[3] for r in rng)
        k=100*(c-min14)/(max14-min14) if max14>min14 else 50
        ks.append(k)
        d=mean(ks)
        typical_vol=median(r[5] for r in rows[i-30:i])
        squeezed=(avg+2*sd < e20+2*tr20 and avg-2*sd > e20-2*tr20)
        volatility.append(tr/c)
        direction=direction15.get(at//(15*MINUTE)*(15*MINUTE),0)
        pullback=1 if e21>e50 and l<=e21<c and c>o else -1 if e21<e50 and h>=e21>c and c<o else 0

        def add(number,side):
            if side:
                out[number].append((at,side))

        if i>=80:
            add(1,crossing(old[12]-old[26],e12-e26))
        if i>=200:
            last10=rows[i-10:i]
            add(3,1 if e50>e200 and c>max(r[2] for r in last10)
                else -1 if e50<e200 and c<min(r[3] for r in last10) else 0)
        add(4,crossing(last_macd,gap))
        if super_dir!=d0:
            add(5,super_dir)
        if adx>25*factor:
            add(6,crossing(last_dmi,di))
        if seed==i-1 and old_streak==1 and streak==2:
            add(7,hs)
        if stack!=last_stack:
            add(8,stack)
        add(9,pullback)
        add(51,pullback if pullback==direction else 0)
        previous_atr=mean(list(true_ranges)[:-1])
        original_pullback=1 if e9-e21>=.5*previous_atr and l<=e9<c-.1*previous_atr and c>o else (
            -1 if e21-e9>=.5*previous_atr and h>=e9>c+.1*previous_atr and c<o else 0)
        if previous_atr/c>=.003:
            add(52,original_pullback)
            add(53,original_pullback if original_pullback==direction else 0)
        add(11,support)
        session_hour=13 if factor==.8 else 14 if factor==1. else 15
        session=t//DAY*DAY+session_hour*60*MINUTE
        if session<=t<session+15*MINUTE:
            openings[t]=(h,l)
        if len(openings)==3 and session+15*MINUTE<=t<session+240*MINUTE:
            if crossing(pc,c,max(p[0] for p in openings.values()))==1:
                add(12,1)
            if crossing(pc,c,min(p[1] for p in openings.values()))==-1:
                add(12,-1)
        add(13,support if support and support*(c-pc)>0 else 0)
        if sd>last_bb_width and abs(z)>=2*factor:
            add(14,sign(z) if sign(z)*last_z<2*factor else 0)
        if prior_tr and abs(c-pc)>prior_tr*factor:
            add(15,sign(c-pc))
        if abs(c-e20)>2*factor*tr20 and abs(pc-old[20])<=2*factor*tr20:
            add(16,sign(c-e20))
        if typical_vol and v>1.5*factor*mean(r[5] for r in past):
            add(17,support)
        if 18 in pending:
            side,level,until=pending[18]
            if i>until or side*(c-level)<-.2*tr:
                pending.pop(18)
            elif (l<=level+.2*tr if side>0 else h>=level-.2*tr) and side*(c-level)>0:
                add(18,side)
                pending.pop(18)
        if support and 18 not in pending:
            pending[18]=(support,ceiling if support>0 else floor,i+10)
        if was_squeezed and not squeezed:
            recent=rows[i-6:i]
            add(19,1 if c>max(r[2] for r in recent) else -1 if c<min(r[3] for r in recent) else 0)
        for side in (1,-1):
            if swing[side]:
                edge=swing[side][-1][1]
                if crossing(pc,c,edge)==side:
                    add(20,side)
        if last_rs<=30<rsi:
            add(21,1)
        elif last_rs>=70>rsi:
            add(21,-1)
        for number in (22,23):
            if number in pending:
                side,edge,until=pending[number]
                if i>until:
                    pending.pop(number)
                elif side*(c-edge)>0:
                    add(number,side)
                    pending.pop(number)
        for number,value,before in ((24,z,last_z),
              (27,(c-mean(prior_close))/pstdev(prior_close) if pstdev(prior_close) else 0,
               (pc-mean(prior_close))/pstdev(prior_close) if pstdev(prior_close) else 0)):
            if before<=-2*factor<value:
                add(number,1)
            elif before>=2*factor>value:
                add(number,-1)
        if t%DAY>=60*MINUTE:
            if last_vwapz<=-2*factor<vwz:
                add(25,1)
            elif last_vwapz>=2*factor>vwz:
                add(25,-1)
        stoch=crossing(last_k-last_d,k-d)
        add(26,stoch if (stoch>0 and k<20 or stoch<0 and k>80) else 0)
        reject=1 if l<floor<c<ceiling else -1 if h>ceiling>c>floor else 0
        add(28,reject)
        if typical_vol and h>l and v>3*factor*typical_vol:
            add(29,1 if pc<rows[i-5][4] and c>=l+(h-l)*2/3
                else -1 if pc>rows[i-5][4] and c<=l+(h-l)/3 else 0)
        if swing[-1] and swing[1]:
            a,b=swing[-1][-1],swing[1][-1]
            move=b[1]-a[1]
            if move>tr and (c>o if a[0]<b[0] else c<o):
                retr=(b[1]-l)/move if a[0]<b[0] else (h-a[1])/move
                if .382<=retr<=.618:
                    add(30,1 if a[0]<b[0] else -1)
        if h>l and v>2*factor*mean(r[5] for r in rows[i-30:i]):
            add(33,1 if c>o and c>=l+.75*(h-l) else -1 if c<o and c<=l+.25*(h-l) else 0)
        for side in (-1,1):
            if swing[side]:
                edge=swing[side][-1][1]
                if side*((h if side>0 else l)-edge)>0 and side*(c-edge)<0:
                    add(34,-side)
        for number in (35,36):
            if number in zones:
                side,low,high,expiry=zones[number]
                if i>expiry or (side>0 and c<low) or (side<0 and c>high):
                    zones.pop(number)
                elif l<=high and h>=low and (side>0 and c>high or side<0 and c<low):
                    add(number,side)
                    zones.pop(number)
        if l>rows[i-2][2]:
            zones[35]=(1,rows[i-2][2],l,i+12)
        elif h<rows[i-2][3]:
            zones[35]=(-1,h,rows[i-2][3],i+12)
        if support and abs(c-o)>=2*factor*tr:
            old_candle=next((r for r in reversed(rows[i-5:i]) if support*(r[4]-r[1])<0),None)
            if old_candle:
                zones[36]=(support,old_candle[3],old_candle[2],i+16)
        oi_i=bisect_right(oi_times,at-MINUTE)-1
        # Use a one-minute publication delay and trade once per report.
        if oi_i>=1 and at-5*MINUTE<=oi_times[oi_i]+MINUTE<=at and interest[oi_i][1]>interest[oi_i-1][1]:
            add(37,sign(c-rows[i-3][4]))
        atr15=prior_tr or tr
        if abs(c-rows[i-5][4])>factor*atr15 and v>typical_vol:
            add(48,sign(c-rows[i-5][4]))
        high_vol=len(volatility)>=30 and tr/c > sorted(volatility)[int(.8*(len(volatility)-1))]
        regime= support if high_vol else pullback if adx>25*factor else -sign(last_z) if abs(last_z)>=2*factor and abs(z)<2*factor else 0
        add(50,regime)
        mids[at]=(c,tr)
        last_macd,last_rs,last_dmi,last_stack,last_vwapz=gap,rsi,di,stack,vwz
        last_k,last_d,last_z,last_bb_width=k,d,z,sd
        was_squeezed=squeezed
    return out,mids
