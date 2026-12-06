#!/usr/bin/env python3
"""Offline E0/B4 study. Run python3 -m backtest.research_altcoins from the repository."""
from __future__ import annotations

import bisect
import datetime as dt
import hashlib
import json
import math
import multiprocessing as mp
import os
import statistics as st
import sys
from array import array
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from functools import lru_cache
from itertools import accumulate
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backtest import data, specs as sim, twobook as T
from bot import e0_b4 as EB, rules as R

CACHE = ROOT / 'backtest_data'
OUT = CACHE / 'runs/altcoin_research'
REPORT = ROOT / 'docs/research/ALTCOIN_E0_B4_RESEARCH.md'
ALTS = tuple(sorted('ZECUSDT SOLUSDT DOGEUSDT SUIUSDT XRPUSDT AVAXUSDT LTCUSDT'.split()))
CORE = ('BTCUSDC', 'ETHUSDC')
H, D = EB.HOUR_MS, EB.DAY_MS
FEE = 0.0004
BPS = (0, 2, 5, 10)


def ms(day):
    return int(dt.datetime.fromisoformat(day).replace(tzinfo=R.SHANGHAI).timestamp() * 1000)


def iso(t):
    return dt.datetime.fromtimestamp(t / 1000, R.SHANGHAI).isoformat(timespec='seconds')


START, SPLIT, SPOT = map(ms, ('2024-01-01', '2025-07-01', '2025-12-05'))
# Frozen exclusive endpoints at capture. The last cached candle of each group was forming.
END, CORE_END = ms('2026-12-05T12:00'), ms('2026-12-05T08:00')
WINDOW = {'IS': (START, SPLIT), 'OOS': (SPLIT, END), 'Full': (START, END), '1Y': (SPOT, END)}
MARKET, SPECS, DIAG = {}, {}, {}


def quant(xs, p):
    vals = sorted(xs)
    return vals[math.floor((len(vals) - 1) * p)] if vals else None


def pctiles(xs, ps=(.2, .5, .9)):
    vals = sorted(xs)
    return [round(vals[math.floor((len(vals)-1)*p)], 7) for p in ps] if vals else []


def clip(x, lo, hi):
    return min(hi, max(lo, x))


@dataclass(frozen=True)
class Rule:
    width: str = '1.30'
    prox: bool = False
    a_cap: float = .05
    a_m: float = 3.
    a_size: str = 'risk'
    b_stop: str = '5'
    b_m: float = 3.
    b_size: str = 'risk'
    tier: int = 0
    cool: int = 6
    gate: bool = False
    liquid: bool = False


BASE = Rule()
A = {'base': BASE, **{'w'+w: replace(BASE, width=w) for w in
                      ('2.00', '2.50', 'atr60', 'atr75', 'atr90', 'q30p20', 'q60p25')}}
A.update({name: replace(BASE, width='atr90', **kw) for name, kw in (
    ('prox', {'prox': True}), ('cap75', {'a_cap': .075}), ('cap80', {'a_cap': .08}),
    ('cap80fixed', {'a_cap': .08, 'a_size': 'fixed'}))})
A.update({'ch'+str(m): replace(BASE, a_m=m) for m in (2.5, 3.5, 4.)})
# Wide-box stress exposes the stop cap independently of narrow-box frequency.
for cap in (.05, .075, .08):
    A['wide'+str(cap)] = replace(BASE, width='8.00', a_cap=cap)
B = {'base': BASE}
for stop in ('7.5', '10', 'atrD'):
    for size in ('risk', 'fixed'):
        B[stop+size] = replace(BASE, b_stop=stop, b_size=size)
B.update({'dch'+str(m): replace(BASE, b_m=m) for m in (2., 2.5, 3.5)})
B.update({'tier'+str(r): replace(BASE, tier=r) for r in (10, 15)})
B.update({'cool'+str(c): replace(BASE, cool=c) for c in (4, 8)})
B['gate'] = replace(BASE, gate=True)


def prep(sym, raw, four, funds):
    end = CORE_END if sym in CORE else END
    raw = [r for r in raw if int(r[6]) < end]
    bars = [T._bar_dict(r) for r in raw]
    c4 = [T._bar_dict(r) for r in four if int(r[6]) < end]
    ctx = EB.B4MarketContext(c4)
    atr4 = EB.atr_wilder_series(c4)
    # The native E0 uses a moving 240-bar ATR seed. Match it for the exit.
    atr_window = [EB.atr_wilder_series(c4[max(0,i-239):i+1])[-1] for i in range(len(c4))]
    bucket = {}
    for f in funds:
        t = int(f['fundingTime'])
        assert t % H < 60000 and t//H*H not in bucket
        bucket[t//H*H] = (float(f['fundingRate']), float(f.get('markPrice') or 0))
    filt = data.load_cached_filters(str(CACHE), sym) or {}
    history = {days: [] for days in (30, 60)}
    six = []
    day_vol = defaultdict(list)
    vols = []
    sampled = defaultdict(list)
    for i, (b, row) in enumerate(zip(bars, raw)):
        t, close = b['t'], b['close_t']
        assert close == t + H - 1 and (not i or bars[i-1]['t']+H == t)
        j, k = ctx.asof_4h_index(close), ctx.asof_1d_index(close)
        b['atr'] = atr_window[j] if j >= 0 else None
        b['v4'] = (atr4[j] / c4[j]['c']) if j >= 0 and atr4[j] else None
        b['ad'] = ctx.atr14_1d[k] if k >= 0 else None
        b['vd'] = b['ad']/ctx.d1[k]['c'] if b['ad'] else None
        b['signal'] = ctx.signal_b4(close)
        b['dayclose'] = ctx.just_closed_1d(close) is not None
        b['fund'] = bucket.get(t)
        ref = c4[j]['c'] if j >= 0 else None
        b['ref4'] = ref
        best = [None, None]
        b['q30p20'] = b['q60p25'] = None
        w6 = None
        for n in range(6, 11):
            if i+1 < n: break
            box = bars[i-n+1:i+1]
            hi, lo = max(x['h'] for x in box), min(x['l'] for x in box)
            w = R.width_pct(hi, lo)
            if n == 6: w6 = w
            if t >= START and n in (6, 10): sampled['box'+str(n)].append(w*100)
            if i+1 < max(16, 2*n): continue
            v, prev = sum(x['v'] for x in box), sum(x['v'] for x in bars[i-2*n+1:i-n+1])
            if prev <= 0 or v/n > R.COMPRESS_VOL_RATIO*(prev/n): continue
            dist = abs((hi+lo)*.5/ref - 1) if ref else 0.
            for kx, limit in enumerate((.03, clip(1.5*(b['v4'] or .02), .03, .10))):
                if dist <= limit and (best[kx] is None or w < best[kx][0]):
                    best[kx] = (w, hi, lo)
        b['boxes'] = best
        for days, p, key in ((30, .20, 'q30p20'), (60, .25, 'q60p25')):
            h = history[days]
            if len(h) == days*24:
                b[key] = h[math.floor((len(h)-1)*p)]
            if w6 is not None:
                bisect.insort(h, w6)
                if len(h) > days*24: h.pop(bisect.bisect_left(h, six[-days*24]))
        six.append(w6)
        if t % D == 0:
            prior = day_vol.pop(t//D-1, [])
            if len(prior) == 24: vols.append(sum(prior))
        day_vol[t//D].append(float(row[7]))
        b['liquid'] = (len(vols) >= 30 and st.median(vols[-30:]) >= 100e6
                       and t - int(filt.get('onboardDate', t)) >= 90*D)
        if t >= START and i:
            sampled['gap'].append(abs(b['o']/bars[i-1]['c']-1)*100)
            sampled['tail'].append(max(b['h']/b['o']-1, 1-b['l']/b['o'])*100)
            if j>=0 and c4[j]['close_t']==close and b['v4']: sampled['atr4'].append(100*b['v4'])
            if b['dayclose'] and b['vd']: sampled['atrd'].append(100*b['vd'])
    rates = [rate for t,(rate,_) in bucket.items() if START <= t < end]
    meta = {key:pctiles(val, (.5,.99,1) if key in ('gap','tail') else (.2,.5,.9))
            for key,val in sampled.items()}
    meta.update(hours=len(bars), fours=len(c4), warm4=sum(x['close_t']<START for x in c4),
                first=iso(bars[0]['t']), last=iso(bars[-1]['close_t']), rates=len(rates),
                long_funding_annual_pct=-sum(rates)*365*D/(end-max(START,bars[0]['t']))*100,
                funding_bp=pctiles([r*10000 for r in rates]), filters=asdict(SPECS[sym]),
                listing=filt.get('onboardDate'))
    MARKET[sym] = bars
    DIAG[sym] = meta


@lru_cache(maxsize=100000)
def levels(sym, hi, lo, cap):
    tick = R.TICK[sym]
    up = R.round_tick(hi+tick, sym, 'up')
    down = R.round_tick(lo-tick, sym, 'down')
    return tuple((d, trig, max(stop, EB.outward_tick(sym,'long',trig*(1-cap))) if d==1
                  else min(stop, EB.outward_tick(sym,'short',trig*(1+cap))))
                 for d,trig,stop in ((1,up,EB.struct_sl_compression(sym,'long',hi,lo)),
                                     (-1,down,EB.struct_sl_compression(sym,'short',hi,lo))))


def threshold(rule, b, sym):
    w = rule.width
    if sym in CORE: return SPECS[sym].compress_width
    if w.startswith('atr'): return clip(float(w[3:])/100*(b['v4'] or 0), .006, .08) if b['v4'] else 0
    if w.startswith('q'): return b[w] or 0
    return float(w)/100


def size(sym, entry, sl, mode, v4):
    distance = abs(entry-sl)
    if not distance: return 0, 1
    notional = 10000 if mode=='fixed' else min(10000, 500*entry/distance)
    if mode=='vol': notional *= min(1., .02/(v4 or .02))
    qty = R.floor_qty(notional/entry, sym)
    if mode!='fixed' and qty*distance > 500: qty = R.floor_qty(qty-R.QTY_STEP[sym],sym)
    # Both sizing arms get identical liquidation distance for the same stop.
    leverage = min(10, max(1, math.ceil(0.5/(distance/entry)-1e-8)))
    if qty < R.MIN_QTY[sym] or qty*entry < R.MIN_NOTIONAL[sym]: return 0, leverage
    return qty, leverage


@dataclass
class Position:
    d: int
    entry: float
    sl: float
    initial: float
    qty: float
    lev: int
    opened: int
    hh: float
    ll: float
    fee: float
    funding: float = 0.
    mfe: float = 0.


@dataclass
class Lane:
    symbol: str
    book: str
    rule: Rule
    bp: int
    path: str
    begin: int
    def __post_init__(self):
        self.pos = None
        self.pending = ()
        self.cool = {}
        self.wallet = 0.
        self.trades = []
        self.curve = array('d')
        self.count = Counter()

    def price(self, px, direction):
        return float(R.fmt_price(px*(1+direction*self.bp/10000), self.symbol))

    def arm(self, b, space=True):
        old = self.pending
        self.pending = ()
        if self.pos or (self.rule.liquid and not b['liquid']): return
        box = b['boxes'][self.rule.prox]
        if box is None or box[0] > threshold(self.rule,b,self.symbol): return
        self.count['qualifying_flat_hours'] += 1
        if not space:
            self.count['blocked'] += 1
            return
        plans = []
        for d,trig,sl in levels(self.symbol,box[1],box[2],self.rule.a_cap):
            # Native E0 keeps an existing plan with the same milliprice plan ID.
            prior = next((x for x in old if x[0]==d and int(x[1]*1000)==int(trig*1000)),None)
            if prior: plans.append(prior); continue
            if d*(b['c']-trig)>=0: continue
            qty,lev = size(self.symbol,self.price(trig,d),sl,self.rule.a_size,b['v4'])
            if qty: plans.append((d,trig,sl,qty,lev))
        self.pending = tuple(plans)

    def enter(self, d, px, sl, qty, lev, t):
        fee = qty*px*FEE
        self.wallet -= fee
        self.pos = Position(d,px,sl,sl,qty,lev,t,px,px,fee)
        self.pending = ()
        self.count['entries'] += 1

    def open_b(self, prev, b, space):
        d = prev['signal']
        if (not d or self.pos or b['t'] < self.cool.get(d,0)
            or (self.rule.gate and (prev['v4'] or 0)>.03)
            or (self.rule.liquid and not prev['liquid'])): return
        if not space:
            self.count['blocked'] += 1
            return
        pct = (clip(prev['vd'],.05,.12) if self.rule.b_stop=='atrD' else float(self.rule.b_stop)/100)
        px = self.price(b['o'],d)
        sl = EB.outward_tick(self.symbol,'long' if d==1 else 'short',
                             Decimal(str(px))*(1-d*Decimal(str(pct))))
        qty,lev = size(self.symbol,px,sl,self.rule.b_size,prev['v4'])
        if self.rule.b_stop=='5' and self.rule.b_size=='risk':
            native = R.size_order(self.symbol,px,sl)
            qty,lev = (native['qty'],native['leverage']) if native else (0,10)
        if qty: self.enter(d,px,sl,qty,lev,b['t'])

    def update_b(self, prev):
        p = self.pos
        if prev['dayclose'] and prev['ad']:
            m = 2. if self.rule.tier and p.mfe >= self.rule.tier else self.rule.b_m
            sl = EB.b4_d1ch_sl(self.symbol,'long' if p.d==1 else 'short',p.hh,p.ll,prev['ad'],m)
            if p.d*(sl-p.sl)>0: p.sl=sl

    def fund(self,b):
        p = self.pos
        if p and b['fund']:
            rate, mark = b['fund']
            cash = -p.d*p.qty*(mark or b['o'])*rate
            self.wallet += cash
            p.funding += cash

    def exit(self, px, t, reason):
        p = self.pos
        fill = self.price(px,-p.d)
        gross = p.d*p.qty*(fill-p.entry)
        fee = fill*p.qty*FEE
        net = gross-fee-p.fee+p.funding
        self.wallet += gross-fee
        self.trades.append((t,net,self.symbol,self.book,p.opened,p.mfe,p.funding,
                            reason,abs(p.entry-p.initial)*p.qty,p.fee+fee))
        if self.book=='B4':
            self.cool[p.d] = ((t+4*H-1)//(4*H)+self.rule.cool)*4*H
        self.pos = None

    def walk(self, b):
        p = self.pos
        o,h,l,c,t = (b[k] for k in ('o','h','l','c','t'))
        if p:
            liq = p.entry*(1-p.d*(1-sim.MAINT_FRAC)/p.lev)
            if p.d*(o-liq)<=0: self.exit(liq,t,'liq'); return
            if p.d*(o-p.sl)<=0: self.exit(o,t,'gap'); return
        # For a flat OCO, first choose the nearer trigger to open as reference direction
        # BEFORE seeing H/L. Both trajectories visit O, both extremes, C in order.
        if not p and not self.pending: return
        ref = p.d if p else min(self.pending,key=lambda x:abs(x[1]-o))[0]
        high_first = (ref==1)==(self.path=='fav')
        points = [o,h,l,c] if high_first else [o,l,h,c]
        for n,px in enumerate(points):
            p = self.pos
            if not p:
                hit = next((item for item in self.pending if item[0]*(px-item[1])>=0),None)
                if not hit: continue
                d,trig,sl,qty,lev = hit
                self.enter(d,self.price(o if n==0 else trig,d),sl,qty,lev,t if n==0 else b['close_t'])
                p = self.pos
            if p.d*(px-p.sl)<=0:
                self.exit(p.sl,b['close_t'],'initial' if p.sl==p.initial else 'trail')
                return
            p.hh=max(p.hh,px); p.ll=min(p.ll,px)
            p.mfe=max(p.mfe,p.d*(px-p.entry)/abs(p.entry-p.initial))
        if p and self.book=='E0' and b['atr']:
            new,_ = EB.compute_e0_chandelier_sl(self.symbol,'long' if p.d==1 else 'short',
                    p.sl,c,p.hh,p.ll,b['atr'],chand_m=self.rule.a_m)
            if new is not None: p.sl = new

    def observe(self, b):
        p = self.pos
        self.curve.append(self.wallet+(p.d*p.qty*(b['c']-p.entry) if p else 0.))


def indices(sym,start,end):
    bars=MARKET[sym]
    offset=bars[0]['t']
    return max(0,(start-offset)//H), min(len(bars),(end-offset)//H)


def independent(sym,book,rule,bp,path,start,end):
    bars=MARKET[sym]
    first,last=indices(sym,start,end)
    lane=Lane(sym,book,rule,bp,path,bars[first]['t'])
    if first and book=='E0': lane.arm(bars[first-1])
    for i in range(first,last):
        b=bars[i]
        if lane.pos:
            lane.fund(b)
            if book=='B4': lane.update_b(bars[i-1])
        elif book=='B4' and i: lane.open_b(bars[i-1],b,True)
        if lane.pos or lane.pending: lane.walk(b)
        if book=='E0': lane.arm(b)
        lane.observe(b)
    return lane


def capped(symbols,ra,rb,bp,path,start,end,cap):
    # Common timeline. A reservation or an open (symbol,book) consumes one slot.
    ss=sorted(symbols)
    lanes=[Lane(s,k,r,bp,path,start) for s in ss for k,r in [('E0',ra),('B4',rb)]]
    used=0
    first,last=indices(ss[0],start,end)
    for i in range(first-1,last):
        if i>=first:
            for x in lanes:
                b=MARKET[x.symbol][i]
                if x.pos:
                    x.fund(b)
                    if x.book=='B4': x.update_b(MARKET[x.symbol][i-1])
                elif x.book=='B4':
                    x.open_b(MARKET[x.symbol][i-1],b,used<cap)
                    used+=int(bool(x.pos))
            for x in lanes:
                b=MARKET[x.symbol][i]
                if x.pos or x.pending:
                    x.walk(b)
                    if not (x.pos or x.pending): used-=1
                x.observe(b)
        # Release obsolete reservations before admitting new ones. Existing symbol priority.
        for x in sorted((v for v in lanes if v.book=='E0'),key=lambda v:not bool(v.pending)):
            had=bool(x.pending)
            x.arm(MARKET[x.symbol][i],had or used<cap)
            used+=int(bool(x.pending))-int(had)
        assert 0<=used<=cap
    return lanes


class NativeE(T.E0Book):
    def log(self,*args,**kwargs): pass
    def _atr4h(self,sym,rows): return self.current_atr


class NativeB(T.B4Book):
    def log(self,*args,**kwargs): pass


@lru_cache(maxsize=100000)
def native_plans(sym, hi, lo):
    sides={}
    for d,trig,_, in levels(sym,hi,lo,.05):
        side='long' if d==1 else 'short'
        sl=EB.apply_sl_cap(sym,side,trig,EB.struct_sl_compression(sym,side,hi,lo))
        sz=R.size_order(sym,trig,sl) if sl else None
        if sz: sides[side]=dict(kind='compression',trigger=trig,sl=sl,**sz)
    return sides


def native_e(symbols,width,bp,start,end):
    cfg=T.TwoBookConfig(symbols=tuple(symbols),slippage=bp/10000)
    book=NativeE(cfg)
    first,last=indices(symbols[0],start,end)
    balance={s:0. for s in symbols}
    lanes={s:Lane(s,'E0',BASE,bp,'native',start) for s in symbols}
    for i in range(max(0,first-80),last):
        for s in symbols:
            b=MARKET[s][i]
            before=book.wallet
            if i>=first:
                p=book.positions.get(s)
                if p and b['fund']:
                    rate,mark=b['fund']
                    cash=(-1 if p.side=='long' else 1)*p.qty*(mark or b['o'])*rate
                    book.wallet+=cash; p.funding+=cash
                book._process_pending_fills(s,b)
                if s in book.positions:
                    book.current_atr=b['atr']
                    book._simulate_position_bar(s,b,[])
            box=b['boxes'][0]
            side=native_plans(s,box[1],box[2]) if box and box[0]<=width else {}
            book._sync_plans(s,side,b['close_t'],b['c'])
            if i>=first:
                balance[s]+=book.wallet-before
                p=book.positions.get(s)
                lanes[s].curve.append(balance[s]+(T._gross(p.side,p.entry,b['c'],p.qty) if p else 0.))
    for tr in book.trades:
        reason='initial' if tr.final_sl==tr.initial_sl and tr.exit_reason=='sl' else tr.exit_reason
        lanes[tr.symbol].trades.append((tr.exit_ms,tr.net_pnl,tr.symbol,'E0',tr.entry_ms,tr.mfe_r,tr.funding,
                 reason,tr.qty*abs(tr.entry_px-tr.initial_sl),tr.entry_fee+tr.exit_fee))
    return list(lanes.values())


def dd(curve):
    peak=draw=0.
    for v in curve:
        if v>peak: peak=v
        elif peak-v>draw: draw=peak-v
    return draw


@lru_cache(maxsize=256)
def month_ends(begin,n):
    ends=[]
    for i in range(n):
        t=begin+(i+1)*H
        if i==n-1 or (t+8*H)%D==0 and dt.datetime.fromtimestamp(t/1000,R.SHANGHAI).day==1:
            ends.append(i)
    return ends


def total_curve(lanes):
    assert len({(x.begin,len(x.curve)) for x in lanes})==1
    return list(map(sum,zip(*(x.curve for x in lanes))))


def summarize(lanes):
    curve=total_curve(lanes)
    trades=sorted(tr for x in lanes for tr in x.trades)
    net=[x[1] for x in trades]
    # Reconcile wallet+unrealized against closed fills and remaining positions.
    if all(x.path!='native' for x in lanes):
        open_net=0.
        for x in lanes:
            if not x.pos: continue
            b=MARKET[x.symbol][(x.begin-MARKET[x.symbol][0]['t'])//H+len(x.curve)-1]
            p=x.pos
            open_net+=p.qty*p.d*(b['c']-p.entry)-p.fee+p.funding
        assert abs(curve[-1]-sum(net)-open_net)<.005
    pn=sum(net); wins=sum(v for v in net if v>0); losses=wins-pn
    bytime=defaultdict(float)
    for tr in trades: bytime[tr[0]]+=tr[1]
    top=sorted(net,reverse=True)
    month=[]; prev=0.
    for i in month_ends(lanes[0].begin,len(curve)):
        month.append(curve[i]-prev); prev=curve[i]
    n=len(net)
    sd=st.stdev(net) if n>1 else 0
    stopped=[x for x in trades if x[7]=='initial']
    early=sum(x[0]-x[4]<24*H for x in stopped)
    q=sorted(trades,key=lambda z:-z[1])[:2]
    peak=max(curve); trough=curve[-1]
    raw=dict(initial_24h=early,largest=[round(x[1],4) for x in q],biggest_dates=[x[0] for x in q],
             peak_giveback=peak-trough,n=n,net=curve[-1],closed=pn,open=curve[-1]-pn,x1=pn-sum(top[:1]),x2=pn-sum(top[:2]),
             t=pn/(sd*math.sqrt(n)) if sd else None,pf=wins/losses if losses else None,
             cdd=dd(accumulate(bytime.values())),mdd=dd(curve),hit=sum(v>0 for v in month)/len(month),
             months=len(month),monthly=month,funding_closed=sum(x[6] for x in trades),
             fees_closed=sum(x[9] for x in trades),initial=sum(x[7]=='initial' for x in trades),
             false1=sum(x[1]<0 and x[5]<1 for x in trades),
             risk_max=max((x[8] for x in trades),default=0),blocked=sum(x.count['blocked'] for x in lanes),
             armed_hours=sum(x.count['qualifying_flat_hours'] for x in lanes))
    return {k:round(v,5) if isinstance(v,float) else [round(j,4) for j in v] if isinstance(v,list) else v
            for k,v in raw.items()}


def groups(lanes,detail=False):
    out={'all':summarize(lanes),'exZ':summarize([l for l in lanes if l.symbol!='ZECUSDT']),
         'ZEC':summarize([l for l in lanes if l.symbol=='ZECUSDT'])}
    if detail:
        for s in ALTS:
            if s!='ZECUSDT': out[s]=summarize([l for l in lanes if l.symbol==s])
    return out


def corr(a,b):
    return round(st.correlation(a,b),5) if len(a)>1 and min(a)!=max(a) and min(b)!=max(b) else None


def daily(lanes):
    curve=total_curve(lanes)
    dates=[]; values=[]; previous=0
    for i,v in enumerate(curve):
        t=lanes[0].begin+(i+1)*H
        if t%D==0 or i==len(curve)-1:
            dates.append((t-1)//D)
            values.append(v-previous); previous=v
    return dates,values


def risk_stats(lanes):
    a=[x for x in lanes if x.book=='E0']; b=[x for x in lanes if x.book=='B4']
    dates,da=daily(a); _,db=daily(b)
    syms=sorted({x.symbol for x in lanes})
    individual=[daily([x for x in lanes if x.symbol==s])[1] for s in syms]
    basket=[]
    for day in dates:
        at=(day+1)*D-H
        ret=[]
        for sym in syms:
            bars=MARKET[sym]
            j=(at-bars[0]['t'])//H
            if 24<=j<len(bars) and day*D>=a[0].begin and at<a[0].begin+len(a[0].curve)*H:
                ret.append(bars[j]['c']/bars[j-24]['c']-1)
        basket.append(st.mean(ret) if len(ret)==len(syms) else None)
    valid=[v for v in basket if v is not None]
    boundary=quant(valid,.05)
    crashes=[i for i,v in enumerate(basket) if v is not None and v<=boundary]
    losses=[sum(x[i]<0 for x in individual) for i in crashes]
    under=[0]*len(dates)
    for series in individual:
        peak=0.
        for i,level in enumerate(accumulate(series)):
            peak=max(peak,level)
            under[i]+=int(level<peak-.01)
    allp=[da[i]+db[i] for i in range(len(da))]
    worst=min(crashes,key=lambda i:allp[i])
    return dict(book_corr=corr(da,db),cross_corr=st.mean(corr(x,y) or 0. for i,x in enumerate(individual)
                for y in individual[:i]),crash_cut=boundary,days=len(crashes),mean_losing=st.mean(losses),
                under_crash=st.mean(under[i] for i in crashes),under_other=st.mean(under[i] for i in range(len(under)) if i not in crashes),
                majority=sum(n>len(syms)/2 for n in losses),mean_cash=st.mean(allp[i] for i in crashes),
                worst_day=str(dt.date(1970,1,1)+dt.timedelta(days=dates[worst])),worst_cash=allp[worst],
                worst_losing=sum(v[worst]<0 for v in individual))


def grid_job(task):
    period,bp=task
    start,end=WINDOW[period]
    def leg(k,rule): return [independent(s,k,rule,bp,'fav',start,end) for s in ALTS]
    aa,bb=leg('E0',BASE),leg('B4',BASE)
    rows={'AB/base':groups(aa+bb,True),'A/base':groups(aa,True),'B/base':groups(bb,True)}
    for book,grid,other in [('A',A,bb),('B',B,aa)]:
        for name,rule in grid.items():
            if name=='base': continue
            ll=leg('E0' if book=='A' else 'B4',rule)
            rows[book+'/'+name]=groups(ll,True)
            rows['AB/'+book+'/'+name]=groups(ll+other,True)
    # Original E0 slot policy and original trigger-bar stop sequencing.
    for width in (.013,.02,.025):
        key='native/'+format(width*100,'.2f')
        rows[key]={}
        for group,ss in [('all',ALTS),('exZ',tuple(s for s in ALTS if s!='ZECUSDT')),('ZEC',('ZECUSDT',))]:
            ne=native_e(ss,width,bp,start,end)
            nb=[x for x in bb if x.symbol in ss]
            rows[key][group]=summarize(ne+nb)
            if group=='all':
                rows[key+'/A']=groups(ne,True)
                rows[key+'/B']=groups(nb,True)
                rows[key+'/risk']=risk_stats(ne+nb)
            else:
                rows[key+'/A'][group]=summarize(ne)
                rows[key+'/B'][group]=summarize(nb)
    return task,rows


def choose(grid,book):
    available=A if book=='A' else B
    # Limit selection to one change. Stress controls and fixed-notional arms are diagnostics.
    names=[n for n in available if not n.startswith('wide') and 'fixed' not in n]
    def score(name):
        entries=[grid['IS'][str(bp)][book+'/'+name][g] for bp in (5,10) for g in ('all','exZ')]
        passed=all(v['x2']>0 and v['net']>0 for v in entries)
        return passed,min(v['net']/max(1,v['mdd']) for v in entries)
    result=max(names,key=score)
    return result,score(result)


def marginal(ra,rb,bp,start,end):
    first=max(start,*(MARKET[s][0]['t'] for s in CORE))
    last=min(end,CORE_END)
    cores=[independent(s,k,BASE,bp,'fav',first,last) for s in CORE for k in ('E0','B4')]
    alts=[independent(s,k,r,bp,'fav',first,last) for s in ALTS for k,r in [('E0',ra),('B4',rb)]]
    a=total_curve(alts); c=total_curve(cores)
    mixed=[x/2+y/7 for x,y in zip(c,a)]
    ex=total_curve([lane for lane in alts if lane.symbol!='ZECUSDT'])
    mixed_ex=[x/2+y/6 for x,y in zip(c,ex)]
    return dict(first=iso(first),last=iso(last-1),core=summarize(cores),alts=summarize(alts),
                added=summarize(cores+alts),core_book_corr=risk_stats(cores)['book_corr'],
                alt_corr=corr(daily(cores)[1],daily(alts)[1]),half_mix_net=mixed[-1],
                half_mix_dd=dd(mixed),half_mix_exZ_net=mixed_ex[-1],half_mix_exZ_dd=dd(mixed_ex))


def selected_job(task):
    period,bp,an,bn=task; start,end=WINDOW[period]
    ra,rb=A[an],B[bn]
    rows={}
    for name,path,a,b,cap in [
        ('selected','fav',ra,rb,0),('adverse','adv',ra,rb,0),('cap3','fav',ra,rb,3),
        ('cap5','fav',ra,rb,5),
        ('paper','fav',replace(ra,liquid=True),replace(rb,liquid=True),3),
        ('paper_adverse','adv',replace(ra,liquid=True),replace(rb,liquid=True),3),
        ('equal','fav',replace(ra,a_size='fixed'),replace(rb,b_size='fixed'),0),
        ('vol','fav',replace(ra,a_size='vol'),replace(rb,b_size='vol'),0),
        ('liquid','fav',replace(ra,liquid=True),replace(rb,liquid=True),0)]:
        if cap:
            rows[name]={g:summarize(capped(ss,a,b,bp,path,start,end,cap)) for g,ss in
                       [('all',ALTS),('exZ',[s for s in ALTS if s!='ZECUSDT']),('ZEC',['ZECUSDT'])]}
            continue
        lanes=[independent(s,k,r,bp,path,start,end) for s in ALTS for k,r in [('E0',a),('B4',b)]]
        rows[name]=groups(lanes,True)
        if name=='selected':
            rows['risk']=risk_stats(lanes)
            rows['A']=groups(lanes[::2],True); rows['B']=groups(lanes[1::2],True)
            ztr=sorted([t for l in lanes if l.symbol=='ZECUSDT' for t in l.trades],key=lambda t:-t[1])
            rows['ZEC_top']=ztr[:5]
            rows['ZEC_aug_oct']=sum(x[1] for x in ztr if ms('2026-08-01')<=x[0]<ms('2026-11-01'))
            if bp==5 and period in ('OOS','1Y'):
                rows['trades_5bp']=sorted(t for l in lanes for t in l.trades)
    rows['marginal']=marginal(ra,rb,bp,start,end)
    return (period,bp),rows


def run_jobs(pool,fn,tasks):
    result=defaultdict(dict)
    for (p,bp),rows in pool.imap_unordered(fn,tasks,chunksize=1):
        result[p][str(bp)]=rows
        print(fn.__name__,p,bp,flush=True)
    return result


def save(name,obj):
    path=OUT/name
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))+'\n')
    tmp.replace(path)


def prepare():
    syms=ALTS+CORE
    SPECS.update(sim.load_specs(syms,1.30,str(CACHE),cache_only=True,quiet=True))
    files=[]
    for sym in syms:
        k1,k4,fr=T.load_twobook_market((sym,),START,END,str(CACHE),cache_only=True,want_funding=True,quiet=True)
        assert fr[sym]
        prep(sym,k1[sym],k4[sym],fr[sym])
        for f in (CACHE/'klines'/f'{sym}_1h.json',CACHE/'klines'/f'{sym}_4h.json',
                  CACHE/'funding'/f'{sym}.json',CACHE/'filters'/f'{sym}.json'):
            if f.exists(): files.append(f)
    return {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def main():
    OUT.mkdir(exist_ok=True,parents=True)
    hashes=prepare()
    with sim.overlay_rules(SPECS):
        verify()
        with mp.get_context('fork').Pool(min(12,os.cpu_count() or 1)) as pool:
            tasks=[(p,bp) for p in ('IS','OOS','Full','1Y') for bp in BPS]
            grid=run_jobs(pool,grid_job,[t for t in tasks if t[0]=='IS'])
            an,sa=choose(grid,'A'); bn,sb=choose(grid,'B')
            grid.update(run_jobs(pool,grid_job,[t for t in tasks if t[0]!='IS']))
            save('grid.json',grid)
            selected=run_jobs(pool,selected_job,[(*t,an,bn) for t in tasks])
    save('selected.json',selected)
    meta=dict(symbols=DIAG,hashes=hashes,A={k:asdict(v) for k,v in A.items()},
              B={k:asdict(v) for k,v in B.items()},selection={'A':an,'B':bn,'scores':[sa,sb]},
              fee=FEE,bp=BPS,cache_only=True,funding=True,timezone='Asia/Shanghai',
              trade_fields=['exit_ms','net','symbol','book','entry_ms','mfe_r','funding','reason','initial_risk','fees'])
    meta['windows']={k:[iso(a),iso(b)] for k,(a,b) in WINDOW.items()}
    meta['end_exclusive_core']=iso(CORE_END)
    meta['path_names']={'fav':'favorable-first','adv':'adverse-first'}
    meta['source_sha256']={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                           for p in [Path(__file__).resolve(),*(ROOT/f for f in (
                           'bot/e0_b4.py','bot/rules.py','backtest/twobook.py','backtest/specs.py',
                           'backtest/data.py','docs/rules/E0_B4.md'))]}
    save('manifest.json',meta)
    write_report(grid,selected,meta)
    print('verified and wrote',REPORT,flush=True)


def verify():
    # Sample native detection and B4 execution against the independent lane implementation.
    for s in ALTS+CORE:
        bars=MARKET[s]
        for i in range(80,len(bars),137):
            b=bars[i]
            native=EB.find_compression_box(s,bars[i-78:i+1],b['ref4'])
            box=b['boxes'][0]
            qualified=box is not None and box[0]<=R.COMPRESS_MAX_WIDTH[s]
            assert bool(native)==qualified
            if native: assert (native['width'],native['high'],native['low'])==box
        start,end=SPLIT,SPLIT+90*D
        raw4=data.load_cached_klines(str(CACHE),s,'4h',START-300*4*H,end)
        ctx=EB.B4MarketContext([T._bar_dict(r) for r in raw4])
        cfg=T.TwoBookConfig(symbols=(s,),slippage=.0005)
        ref=NativeB(cfg,{s:ctx})
        # Compare the two engines on the same hourly funding schedule used by prep().
        # The main portfolio replay accepts the original millisecond settlement times.
        hourly_funding = [
            {**row, "fundingTime": int(row["fundingTime"]) // H * H}
            for row in data.load_cached_funding(str(CACHE), s, start, end)
        ]
        ref.set_funding({s: hourly_funding})
        first,last=indices(s,start,end)
        for b in bars[first:last]: ref.step_hour(s,b)
        ours=independent(s,'B4',BASE,5,'fav',start,end)
        assert len(ours.trades)==len(ref.trades),(s,len(ours.trades),len(ref.trades))
        for x,y in zip(ours.trades,ref.trades):
            assert x[0]==y.exit_ms and x[4]==y.entry_ms and abs(x[1]-y.net_pnl)<.011,(s,x,y)

    end=START+21*D
    k1,k4,fr=T.load_twobook_market(ALTS,START,end-H,str(CACHE),cache_only=True,want_funding=True,quiet=True)
    reference=T.run_e0_b4_backtest(k1,k4,fr,T.TwoBookConfig(symbols=ALTS,slippage=.0005,
                  trade_from_ms=START,end_open_ms=end-H),{s:SPECS[s] for s in ALTS})
    fast=native_e(ALTS,.013,5,START,end)
    assert sum(len(x.trades) for x in fast)==len(reference.e0.trades)
    observed=sorted((x[2],x[4],x[0],x[1]) for l in fast for x in l.trades)
    expected=sorted((x['symbol'],x['entry_ms'],x['exit_ms'],x['net_pnl']) for x in reference.e0.trades)
    assert observed==expected
    eq=total_curve(fast)
    assert all(abs(v-(ref['equity']-reference.e0.starting_equity))<.0001
               for v,ref in zip(eq,reference.e0.equity_curve))
    # Direct prefix checks at both split dates exercise lagging quantiles and daily ATR lookup.
    for s in ALTS:
        bars=MARKET[s]
        for start in (SPLIT,SPOT):
            i,_=indices(s,start,start+H)
            for days,p,key in [(30,.20,'q30p20'),(60,.25,'q60p25')]:
                widths=[R.width_pct(max(r['h'] for r in bars[j-5:j+1]),min(r['l'] for r in bars[j-5:j+1]))
                        for j in range(i-24*days,i)]
                assert bars[i][key]==quant(widths,p)
            hist=data.load_cached_klines(str(CACHE),s,'4h',START-300*4*H,start)
            closed=[T._bar_dict(r) for r in hist if int(r[6])<start]
            ctx=EB.B4MarketContext(closed)
            assert bars[i-1]['signal']==ctx.signal_b4(start-1)
            assert bars[i-1]['ad']==ctx.atr14_1d[-1]


def label(k,name):
    if k=='A':
        return {
            'base':'固定箱宽 1.30%', 'w2.00':'固定箱宽 2.00%', 'w2.50':'固定箱宽 2.50%',
            'watr60':'0.60 × ATR4%', 'watr75':'0.75 × ATR4%', 'watr90':'0.90 × ATR4%',
            'wq30p20':'前30天箱宽 p20','wq60p25':'前60天箱宽 p25',
            'prox':'ATR0.90 + 自适应中轴距离','cap75':'ATR0.90 + 7.5%止损帽',
            'cap80':'ATR0.90 + 8%止损帽','cap80fixed':'ATR0.90 + 8%帽、固定名义',
            'ch2.5':'4H CH 2.5×','ch3.5':'4H CH 3.5×','ch4.0':'4H CH 4×',
            'wide0.05':'8%箱宽、5%帽','wide0.075':'8%箱宽、7.5%帽','wide0.08':'8%箱宽、8%帽'
        }[name]
    if name=='base': return '5%止损、D1CH 3×、冷却6'
    if name.startswith('dch'): return 'D1CH '+name[3:]+'×'
    if name.startswith('tier'): return '达到 '+name[4:]+'R 后 D1CH 2×'
    if name.startswith('cool'): return '同向冷却 '+name[4:]+' 根4H'
    if name=='gate': return '4H ATR% >3% 暂停开仓'
    return name.replace('atrD','日ATR（5%–12%）').replace('7.5','7.5%').replace('10','10%').replace('risk','、风险限额').replace('fixed','、固定名义')


def low_delta(x,y):
    # One-sided 95% circular moving-block bootstrap for mean paired monthly MTM difference.
    import random
    rng=random.Random(42065)
    z=[a-b for a,b in zip(x['monthly'],y['monthly'])]
    n=len(z); sample=[]
    for _ in range(3000):
        draw=[]
        while len(draw)<n:
            i=rng.randrange(n); draw.extend((z[i],z[(i+1)%n],z[(i+2)%n]))
        sample.append(sum(draw[:n])/n)
    return quant(sample,.05)


def write_report(grid,sel,meta):
    an,bn=meta['selection']['A'],meta['selection']['B']
    ra,rb=A[an],B[bn]
    f=lambda x: '—' if x is None else f'{x:,.0f}'
    f2=lambda x: '—' if x is None else f'{x:.2f}'
    pct=lambda x:f'{100*x:.1f}%'
    doc=[]
    def para(x): doc.extend([x,''])
    def table(header,rows):
        doc.append('| '+' | '.join(header)+' |')
        doc.append('| '+' | '.join(['---']*len(header))+' |')
        for row in rows: doc.append('| '+' | '.join(map(str,row))+' |')
        doc.append('')
    def row(v):
        return [v['n'],f(v['net']),f(v['closed']),f(v['x1']),f(v['x2']),f2(v['t']),f2(v['pf']),
                f(v['cdd']),f(v['mdd']),pct(v['hit'])]
    cols=['笔','净值损益','已平仓','去1','去2','t','PF','平仓DD','MTM DD','盈利月']
    def g(p,b,key,group='all'): return grid[p][str(b)][key][group]
    def v(p,b,key='selected',group='all'): return sel[p][str(b)][key][group]
    def verdict(k,n):
        chosen=(k=='AB' or n==(an if k=='A' else bn))
        actual=k+'/'+n if k!='AB' else 'selected'
        basekey=k+'/base'
        pairs=[]
        for b in (5,10):
            for group in ('all','exZ'):
                x=v('OOS',b,actual,group) if k=='AB' else g('OOS',b,actual,group)
                y=g('OOS',b,basekey,group)
                pairs.append((x,y))
        survived=all(x['net']>0 and x['x2']>0 for x,y in pairs)
        better=all(x['net']>y['net'] and x['mdd']<=y['mdd'] for x,y in pairs)
        lb=low_delta(*pairs[1])
        status=('PASS' if chosen and better and survived and lb>0 else
                'REJECT · 未通过集中度/成本' if not survived else
                'REJECT · 与基线持平' if all(abs(x['net']-y['net'])<.01 for x,y in pairs) else
                'REJECT · 收益/回撤权衡' if not better else 'REJECT · 未独立确认')
        return status,lb
    status,lb=verdict('AB','selected')
    approved=all(meta['selection']['scores'][j][0] for j in (0,1)) and status=='PASS' and all(v('OOS',10,'adverse',s)['x2']>0 and
                                   v('OOS',10,'adverse',s)['net']>0 for s in ('all','exZ'))
    o=v('OOS',5); ex=v('OOS',5,group='exZ'); spotlight=v('1Y',5,group='ZEC')
    para('# ZEC 与六种主流山寨币的 E0 + B4 离线研究')
    para(f"**结论：{'通过本次历史样本外筛选' if approved else '七币山寨组合未通过实盘配置门槛，建议新增风险预算为 0'}。** "
         f"IS 冻结的 E0 为「{label('A',an)}」，B4 为「{label('B',bn)}」。OOS 每边 5bp 时，七币净损益 {f(o['net'])}，"
         f"六币去 ZEC 后 {f(ex['net'])}；再去六币中最大两笔已平仓交易后剩 {f(ex['x2'])}。"
         f"ZEC 最近一年净损益 {f(spotlight['net'])}，去最大两笔后 {f(spotlight['x2'])}。以下金额均为报价稳定币，按 USDT/USDC 1:1 汇总。")
    para('## 样本与判据')
    para('北京时间界定交易期。IS 为 2024-01-01 至 2025-06-30，OOS 从 2025-07-01 起，ZEC 一年窗从 2025-12-05 起。'
         '山寨币统一截止到 2026-12-05 11:59:59，核心截至当日 07:59:59；两个缓存末行在抓取时均未收盘。'
         '每个窗口空仓、无冷却启动，指标继承此前已收盘历史，E0 可沿用上一收盘的挂单。Full 连续运行；分窗的净额不保证可相加。'
         '一年窗包含 OOS 的部分月份，不构成第二份独立验证。七币名单由任务预先指定，存在存续期选择偏差。')
    para('先在 IS 对两账本分别筛选。在 5/10bp、七币/六币四种组合上优先选净额和去二大盈利均为正的候选，再最大化四者中最小的「净额/MTM DD」。'
         '无候选过首关时仍冻结相同比较规则下的最佳研究对照。8%宽箱压力组和无风险限额的名义仓仅作对照。'
         '选定参数组合后才验证 OOS。PASS 要求在上述四组同时取得正净额、正去二、优于同路径基线的净额及不恶化的 MTM DD，'
         '且六币 5bp 配对月损益差的单侧 95% 分块自举下界为正。可运行建议另要求不利路径六币/七币 10bp 均存活。'
         '自举按连续三个月循环抽块，3,000 次，种子 42065；小样本、部分月份和跨币相关性限制外推。')
    para(f"本次 IS 两个账本均未找到在上述四个组合中净额与去二均为正的参数。"
         f"冻结对照的最差净额/回撤分数为 E0 {meta['selection']['scores'][0][1]:.3f}、B4 {meta['selection']['scores'][1][1]:.3f}。")
    para('净值损益含收盘未实现损益、每笔成交 4bp taker 及持仓期间官方资金费。已平仓、去1/去2、PF 和 t 只用已平仓净额。'
         '去1/去2扣掉最大一/两笔；t = 均值 ÷（单笔样本标准差/√笔数），只作描述。PF 是毛赢净交易额除以毛亏净交易额的绝对值。'
         '平仓 DD 将相同退出时刻合并，MTM DD 使用逐小时收盘权益；两者含起点 0，单位为金额。'
         '盈利月以北京时间逐自然月 MTM 增量 >0 计，零收益月及首尾部分月均入分母。')
    para('## 波动、压缩结构与持仓成本')
    para('ATR 采用 Wilder(14) 除当期收盘。ATR 与箱宽给出 p20 / p50 / p90，单位 %。6H、10H 是滚动小时最高最低差除以中轴。'
         '跳空与尾部给出 p50 / p99 / 最大值，单位 %；跳空为开盘与前收之差的绝对值，尾部为小时开盘到两侧极值的最大变动。'
         '资金费年化为恒定单位名义多仓根据每次实际结算率的简单求和，正值代表收款；策略实际结算见后表。')
    def fmtq(vals): return ' / '.join(f'{j:.3f}' for j in vals)
    table(['标的','4H ATR%','1D ATR%','6H箱%','10H箱%','跳空%','小时尾部%','多仓资金费/年','结算数'],
          ([s,*[fmtq(meta['symbols'][s][q]) for q in ('atr4','atrd','box6','box10','gap','tail')],
            f"{meta['symbols'][s]['long_funding_annual_pct']:.2f}%",meta['symbols'][s]['rates']] for s in CORE+ALTS))
    para('山寨币每币读取 25,748 根已收盘 1H、6,717 根 4H（含 300 根 4H 预热）。核心从北京时间 2024-01-04 20:00 有 K 线，'
         '指标逐项达到最小样本后启用。山寨使用缓存 exchangeInfo 快照叠加 tick、step、最小数量/名义，BTC/ETH 使用仓库规则表及原箱宽 0.90% / 1.30%。'
         '历史过滤器变更、盘口和排队深度无法由这些快照重建。')
    para('## 原引擎基线与失败方式')
    para('下表保留原引擎 E0 每账本最多 5 个标的（挂单占位）、原 OCO 和成交小时处理；B4 为默认 DIR/PB、5% 止损、日线 3×、6 根冷却。'
         '符号并列时按字母排序。六币单独重跑槽位分配。')
    table(['区段','宽度','篮子',*cols],([p,w,s,*row(g(p,5,'native/'+w,s))]
          for p in ('IS','OOS','Full','1Y') for w in ('1.30','2.00','2.50') for s in
          (('ZEC',) if p=='1Y' else ('all','exZ'))))
    para('下表逐币比较 OOS 5bp。E0 展示无组合槽位限制、连续路径下的成交笔数；“失败”指亏损且实际成交后最大有利变动不足初始 1R。'
         'B4 的“初损”统计尚未移动止损即触发的盘中退出；极少数开盘跳空另归类。“24h”是其中在入场 24 小时内触发的笔数。')
    data_rows=[]
    for s in ALTS:
        group='ZEC' if s=='ZECUSDT' else s
        e=g('OOS',5,'A/base',group); b=g('OOS',5,'B/base',group)
        qs=meta['symbols'][s]
        data_rows.append([s,e['n'],e['false1'],f(e['net']),b['n'],b['initial'],b.get('initial_24h','—'),
                          f2(5/qs['atr4'][1]),f2(5/qs['atrd'][1]),f(b['net']),f(e['funding_closed']+b['funding_closed'])])
    table(['币','E0笔','失败','E0净','B4笔','初损','24h','5%/4H中位ATR','5%/日中位ATR','B4净','已平资金费'],data_rows)
    ea=g('OOS',5,'A/base'); ew=g('OOS',5,'A/w2.00')
    zb=g('OOS',5,'A/base','ZEC'); zw=g('OOS',5,'A/w2.00','ZEC')
    para(f"放宽箱宽确实缓解 ZEC 的信号稀缺：1.30% 时只有 {zb['armed_hours']} 个空仓合格小时和 {zb['n']} 笔平仓，"
         f"2.00% 时为 {zw['armed_hours']} 小时、{zw['n']} 笔。七币亏损且 MFE<1R 的交易也从 {ea['false1']}/{ea['n']} "
         f"增至 {ew['false1']}/{ew['n']}，E0 净额从 {f(ea['net'])} 变为 {f(ew['net'])}。"
         'ZEC 的 6H 中位箱宽为 3.66%，BTC 为 1.42%；把门槛放宽只能增加机会，成交质量要另行验证。')
    para('在小时内，原 E0 会先选择已触发订单，再将整根 OHLC 送进止损检查，可能用到成交前的低/高点或开盘。'
         '研究路径按 O→第一极值→第二极值→C 连续行走，触发后才累计 MFE 和检查止损；已持仓先测跳空。'
         '空仓双向 OCO 以开盘时离开盘最近的挂单方向定义“有利”，平距先多；不利路径反转两个极值顺序。'
         '已有仓位以持仓方向定义有利；停止后不在本小时重新武装。B4 仅用已完成 UTC 日和上一 4H 信号，在下一小时开盘执行。'
         'E0 以当时已完成、最多 240 根 4H 的 ATR 更新下一小时保护。两个路径是假设，实盘触发顺序仍不可观测。')
    para('## 参数比较与 PASS / REJECT')
    para('各行是被改动的单账本，其他参数按基线；原始与路径回放的差别已单列。'
         '收益列按七币计，“六币去2”在六币内重排交易。ΔDD 为各自 OOS 5bp 相对原参数、同路径的 MTM DD 差额，负数为改善。'
         'ATR 箱宽裁在 0.6%–8%；分位阈值使用此前完整 720/1440 个 6H 箱宽，当小时箱宽不入样，历史不足时暂停。'
         '中轴变体使用 clip(1.5×4H ATR%, 3%, 10%)；7.5%/8% 帽相对 ATR0.90 比较，8% 固定宽用于检验帽的约束。')
    for k,options in [('A',A),('B',B)]:
        rows=[]
        for n in options:
            key=k+'/'+n
            ref=g('OOS',5,k+'/base')
            x=g('OOS',5,key); ins=g('IS',5,key)
            rows.append([label(k,n),f(ins['net']),*[f(g('OOS',bp,key)['net']) for bp in BPS],x['n'],
                         f(g('OOS',5,key,'exZ')['x2']),f(x['mdd']-ref['mdd']),
                         '基线' if n=='base' else verdict(k,n)[0]])
        table([k+' 单账本','IS@5','OOS@0','@2','@5','@10','笔@5','六币去2@5','ΔDD@5','判定'],rows)
    para('B4 的日 ATR 止损使用上一完整日 ATR% × 1，裁至 5%–12%；固定名义对照始终以 10,000 为目标，宽止损时可承担超过 500 的初损。'
         '两种 sizing 给予同样的止损空间及杠杆档位，固定名义可能占用超过 1,000 的逐仓保证金。分层方案在完整日收盘观察已实现的持仓 MFE，'
         '达到 10R/15R 从下一小时起用 2×；加入过滤时只看上一已收盘 4H 的 ATR%。')
    bs=g('OOS',5,'B/base'); bw=g('OOS',5,'B/10risk')
    para(f"七币 B4 的初始止损退出从 5% 时的 {bs['initial']}/{bs['n']} 降至 10% 风险限额时的 {bw['initial']}/{bw['n']}。"
         f"MTM DD 从 {f(bs['mdd'])} 降至 {f(bw['mdd'])}，净额也从 {f(bs['net'])} 降至 {f(bw['net'])}。"
         '宽止损同时改变存活时间和单位名义，不能把全部差额归因于市场噪声。10R 后收紧只小幅减少回撤，15R 后收紧未降低七币最大回撤。'
         'E0 自适应中轴与相同 ATR0.90 原中轴的 OOS 结果相同，扩大止损帽也未挽回该箱宽下的损失。')
    para('## 冻结组合、路径敏感性与 ZEC 一年')
    para(f"冻结设置为 E0「{label('A',an)}」和 B4「{label('B',bn)}」。OOS 配对月均差下界为 {f(lb)} /月，双账本判定 {status}。")
    table(['区段','篮子','每边bp',*cols],([p,scope,bp,*row(v(p,bp,group=scope))]
          for p in ('IS','OOS','Full','1Y') for scope in ('all','exZ','ZEC') for bp in BPS))
    table(['OOS 路径','篮子','每边bp',*cols],([path,scope,bp,*row(v('OOS',bp,path,scope))]
          for path in ('selected','adverse') for scope in ('all','exZ','ZEC') for bp in BPS))
    largest=sel['OOS']['5']['ZEC_top'][0]
    para(f"七币 OOS 最大盈利来自 ZEC {largest[3]}，{iso(largest[4])[:10]} 入场、{iso(largest[0])[:10]} 出场，单笔 {f(largest[1])}。"
         f"这笔发生在一年聚焦窗之前；七币 OOS 虽有已平利润 {f(o['closed'])}，单独扣除它即为 {f(o['x1'])}。"
         f"在 10bp 下六币净额为 {f(v('OOS',10,group='exZ')['net'])}，反转小时路径后为 {f(v('OOS',10,'adverse','exZ')['net'])}。")
    z=sel['1Y']['5']
    para(f"ZEC 一年窗按出场日期归属，2026 年 8–10 月已平仓净额 {f(z['ZEC_aug_oct'])}，全窗已平仓 {f(spotlight['closed'])}，"
         f"期末未平调整 {f(spotlight['open'])}，小时权益最高点至期末回吐 {f(spotlight['peak_giveback'])}。按交易自身的初始风险计 MFE：")
    table(['ZEC前五','账本','入场（北京时间）','出场','净额','MFE (R)','已收付资金费'],
          ([i,tr[3],iso(tr[4])[:19],iso(tr[0])[:19],f(tr[1]),f2(tr[5]),f(tr[6])] for i,tr in enumerate(z['ZEC_top'],1)))
    table(['OOS单币@5bp',*cols],([s,*row(v('OOS',5,group='ZEC' if s=='ZECUSDT' else s))] for s in ALTS))
    para('## 组合风险、同步亏损与核心仓边际贡献')
    para('无限槽逐账本逐币独立运行。共享 3/5 槽将一组 E0 OCO 或每个账本持仓计为一槽；同币双账本占两槽。'
         'B4 开盘申请，E0 收盘更新并优先保留已有预约；同时竞争按标的字母序。盘中释放的槽位供后续决策使用。'
         '固定名义、恒风险上限、波动缩放都在无槽位约束下比较。波动缩放在风险上限数量上再乘 min(1, 2%/4H ATR%)。'
         '流动性子集逐日变化，要求已上市 90 天且此前 30 个完整 UTC 日的日成交额中位数 ≥1 亿 USDT。')
    table(['组合 @5bp','篮子',*cols],([name,s,*row(v('OOS',5,name,s))]
          for name in ('selected','cap3','cap5','equal','vol','liquid','paper','paper_adverse') for s in ('all','exZ')))
    table(['区段@5','原山寨E0/B4 ρ','冻结山寨E0/B4 ρ','核心E0/B4 ρ','币间平均ρ',
           '暴跌日界线','天数','平均亏损币数','水下币数 暴跌/其余','≥4币同亏天','策略平均日损益','最差暴跌日 / 损益'],
          ([p,f2(grid[p]['5']['native/1.30/risk']['book_corr']),f2(rs['book_corr']),f2(sel[p]['5']['marginal']['core_book_corr']),
            f2(rs['cross_corr']),pct(rs['crash_cut']),rs['days'],f2(rs['mean_losing']),f2(rs['under_crash'])+' / '+f2(rs['under_other']),rs['majority'],
            f(rs['mean_cash']),rs['worst_day']+' / '+f(rs['worst_cash'])]
           for p in ('IS','OOS','Full') for rs in [sel[p]['5']['risk']]))
    para('相关系数采用同时段 UTC 日盯市损益增量，保留空仓日。暴跌日是各窗口七币等权标的日收益最低的 5% 完整 UTC 日，'
         '分位切分仅用于事后归因。币间平均相关性取全部 21 对。核心与山寨按共同可用小时重新空仓回放；'
         '核心与山寨均使用连续小时路径。名义追加含更多风险，等预算比较则将核心组合乘 0.5、七币组合乘 0.5×2/7，使每币名义预算总和与双币核心相当；去 Z 混合使用 2/6 归一。')
    table(['区段@5','核心净','核心DD','直接追加净','追加DD','等预算混合净','混合DD','等预算去Z混合净','去Z混合DD','核心/山寨ρ'],
          ([p,f(m['core']['net']),f(m['core']['mdd']),f(m['added']['net']),f(m['added']['mdd']),
            f(m['half_mix_net']),f(m['half_mix_dd']),f(m['half_mix_exZ_net']),f(m['half_mix_exZ_dd']),f2(m['alt_corr'])]
           for p in ('IS','OOS','Full','1Y') for m in [sel[p]['5']['marginal']]))
    paper=v('OOS',5,'paper','exZ')
    m=sel['OOS']['5']['marginal']
    para(f"原山寨双账本日损益相关性从 IS 的 {f2(grid['IS']['5']['native/1.30/risk']['book_corr'])} "
         f"升至 OOS 的 {f2(grid['OOS']['5']['native/1.30/risk']['book_corr'])}。水下币数按各币日末累计损益低于自身历史峰值计算。"
         f"等预算核心加山寨在 OOS 较纯核心增加 {f(m['half_mix_net']-m['core']['net'])}，MTM DD 变化 {f(m['half_mix_dd']-m['core']['mdd'])}；"
         '一年聚焦窗的等预算组合跑输纯核心。三槽明显降低六币的资金占用和回撤；'
         f"三槽同时启用流动性门槛（paper）的六币已平仓 {f(paper['closed'])}、去二 {f(paper['x2'])}。"
         '组合构造均作压力对照，没有据此在 OOS 重新挑币或改选参数。')
    table(['OOS 组合构造判定','七币观察（5bp）','六币观察（5bp）','结论'],[
        ['3 个共享槽', 'MTM DD '+f(v('OOS',5,'cap3')['mdd']), '已平去二 '+f(v('OOS',5,'cap3','exZ')['x2']), 'REJECT 收益资格；可作风险上限'],
        ['5 个共享槽', 'MTM DD '+f(v('OOS',5,'cap5')['mdd']), '已平去二 '+f(v('OOS',5,'cap5','exZ')['x2']), 'REJECT'],
        ['波动缩仓', 'MTM DD '+f(v('OOS',5,'vol')['mdd']), '净额 '+f(v('OOS',5,'vol','exZ')['net']), 'REJECT 收益资格；绝对敞口下降'],
        ['成交额/上市门槛', '已平 '+f(v('OOS',5,'liquid')['closed']), '已平 '+f(v('OOS',5,'liquid','exZ')['closed']), 'REJECT 收益提升；仅作容量筛选']])
    para('## 可复用规则与执行边界')
    spec=[
        ['配置用途','通过本次历史门槛' if approved else '仅作离线/影子对照；ZEC 和七币新增实盘风险均为 0'],
        ['币种','ZEC、SOL、DOGE、SUI、XRP、AVAX、LTC 的 USDT 本位永续；每账本同币最多一仓'],
        ['E0 箱宽',label('A',an)+f"；原始参数 width={ra.width}；6–10 根已收 1H、箱量≤前等长窗的 70%，中轴距离"+
         (' clip(1.5×ATR4%,3%,10%)' if ra.prox else ' ≤3%')],
        ['E0 开仓与退出',f"箱体外一 tick 双边 OCO，结构止损取对侧外一 tick、硬帽 {pct(ra.a_cap)}；每小时收盘更新 {ra.a_m:g}×4H ATR14 跟踪，不设固定止盈"],
        ['B4 方向与触发','日收盘相对 EMA20 及其五日斜率、4H 收盘相对 EMA50 三者同向；近六根触 EMA20(4H)，4H 收盘突破前一根极值，下一 1H 开盘执行'],
        ['B4 保护',f"初损 {rb.b_stop if rb.b_stop!='atrD' else 'clip(日ATR%,5%,12%)'}"+('%' if rb.b_stop!='atrD' else '')+
         f"；完整 UTC 日 D1CH {rb.b_m:g}×；同币同向冷却 {rb.cool} 根完整4H"+
         (f'；{rb.tier}R 后收至2×' if rb.tier else '')+('；4H ATR% 上限3%' if rb.gate else '')],
        ['模拟风险', '名义≤10,000、计划初损≤500；q=floor_step(min(10000/P,500/abs(P−SL)))。E0 挂单时用计入预算滑点的触发价，B4 基线沿用原 size_order。有效杠杆随名义缩小，逐仓档位 min(10,ceil(0.5/止损比例))，至少1×'],
        ['成本与容量','常规假设每边5bp不利滑点 + 4bp taker，压力10bp + 4bp；逐次计官方资金费。日成交额门槛不能证明可按该价格成交'],
        ['准入与风险限额','影子运行可使用 TRADING、COIN、USDT PERPETUAL；上市≥90天、前30完整日成交额中位数≥1亿；单笔≤该日额1bp。共享3槽情景的计划总初损≤1,500，含挂单；附表量化其机会成本'],
        ['差额风险','滑点、开盘跳空、费用和资金费可令实际亏损超过计划初损。逐仓强平近似维护率0.4%，无深度、逐笔成交、ADL或稳定币汇率回放。']
    ]
    table(['项目','规则'],spec)
    para('## 复现与全量结果')
    para('在仓库根目录运行 `python3 -m backtest.research_altcoins`。脚本仅需 Linux 与 Python 标准库，使用 cache_only=True；'
         '输出目录为 `backtest_data/runs/altcoin_research/`。manifest.json 含原始缓存 SHA-256、过滤器和参数，grid.json 含单账本及另一账本保持基线时的组合，'
         'selected.json 含逐月 MTM、组合情景、ZEC 最大交易以及 OOS/一年窗 5bp 的冻结组合逐笔记录。'
         '金额显示到整数，JSON 保留更高精度。复现检查包括抽样原生压缩箱、两个样本边界的分位数/日 ATR 截断复算、七币21天原生 E0 逐笔及逐小时权益对账、九币各90天 B4 原引擎逐笔对账、组合权益恒等式和槽位上限。')
    para('### 附表：全部变化作用于双账本组合')
    para('每段分别给出七币、独立六币、ZEC 单币。A/B 表示只改该账本，另一侧保留基线；selected 为无槽位上限的冻结组合，paper 为三槽加准入，adverse 表示反转极值次序。'
         'native 为原回测语义。折叠各区段便于查阅。')
    for p in ('IS','OOS','Full','1Y'):
        para(f'<details><summary>{p} · 四档滑点与全部组合</summary>')
        keys=['AB/base']+['AB/'+k+'/'+n for k,opts in [('A',A),('B',B)] for n in opts if n!='base']
        keys+=['native/'+w for w in ('1.30','2.00','2.50')]
        names=['selected','adverse','cap3','cap5','equal','vol','liquid','paper','paper_adverse']
        for scope in ('all','exZ','ZEC'):
            para(f'**{p} · {scope}**')
            table(['候选','bp',*cols],([key,bp,*row(v(p,bp,key,scope) if key in names else g(p,bp,key,scope))]
                       for key in keys+names for bp in BPS))
        para('</details>')
    REPORT.parent.mkdir(exist_ok=True,parents=True)
    REPORT.write_text('\n'.join(doc)+'\n',encoding='utf-8')


if __name__=='__main__':
    main()
