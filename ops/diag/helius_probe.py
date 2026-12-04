"""Test nasluchu Heliusa (logsSubscribe na monete): odczyt zdarzen kupna/sprzedazy z logow pump.fun i PumpSwap i porownanie
z API pump.fun. Uruchamiane w kontenerze bota (SOLANA_RPC z .env); nie wypisuje klucza. Workflow: .github/workflows/diag.yml."""
import os,json,time,base64,struct,sys,urllib.request
sys.path.insert(0,'PUMPFUN_ALPHA_RESEARCH_V2_2')
from tools.price_stream import WS, b58encode
PF='https://frontend-api-v3.pump.fun'; CH='solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp'
D={'bddb7fd34ee661ee':'pump','67f4521f2cf57777':'buy','3e2f370aa503dc2a':'sell'}
def get(u): return json.load(urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':'x'}),timeout=20))
g=[c for c in get(PF+'/coins/boards/graduated?limit=30')['coins'] if c['chain_id']==CH][:2]
c2=[c for c in get(PF+'/coins/boards/graduating?limit=30')['coins'] if c['chain_id']==CH][:2]
mints=[c['mint'] for c in g+c2]
print('monety', [(c['symbol'],'PumpSwap') for c in g]+[(c['symbol'],'krzywa') for c in c2])
ws=WS(os.environ['SOLANA_RPC'].replace('https://','wss://'))
for i,m in enumerate(mints):
    ws.send({'jsonrpc':'2.0','id':i+1,'method':'logsSubscribe','params':[{'mentions':[m]},{'commitment':'confirmed'}]})
sub,ev,msgs,errs,t0={},{},0,[],time.time()
unk,per={},{}
def dec(raw):
    k=raw[:8].hex(); t=D.get(k)
    if t=='pump':
        mint=b58encode(raw[8:40]); sol,tok=struct.unpack_from('<QQ',raw,40); buy=raw[56]==1; user=b58encode(raw[57:89])
        return ('buy' if buy else 'sell',user,sol/1e9,tok/1e6,mint)
    if t in('buy','sell'):
        base=struct.unpack_from('<Q',raw,16)[0]; q=struct.unpack_from('<Q',raw,112)[0]; user=b58encode(raw[152:184])
        return (t,user,q/1e9,base/1e6,None)
    return ('?'+k,None,0,0,None)
while time.time()-t0<45:
    m=ws.recv(1.0)
    if not m: continue
    j=json.loads(m)
    if 'id' in j:
        if 'result' in j: sub[j['result']]=mints[j['id']-1]
        else: errs.append(str(j)[:150])
        continue
    v=j.get('params',{}).get('result',{}).get('value',{}); mint=sub.get(j['params'].get('subscription'))
    msgs+=1; per.setdefault(mint,[0,0]); per[mint][0]+=1
    if v.get('err'): continue
    for l in v.get('logs',[]):
        if l.startswith('Program data: '):
            try: d=dec(base64.b64decode(l[14:]))
            except Exception as e: d=('blad',str(e))
            per[mint][1]+=1
            if d[0] in('buy','sell'): ev[v['signature']]=(mint,)+d
            else: unk[d[0]]=unk.get(d[0],0)+1
print('na monete [transakcje, Program data]:',list(per.values()),'inne zdarzenia:',unk)
print('wiadomosci',msgs,'zdarzen kupna/sprzedazy',len(ev),'bledy subskrypcji',errs[:2])
ok=tot=0
for m in mints:
    for t in get(f'{PF}/trades/{CH}/{m}?limit=100').get('trades',[]):
        e=ev.get(t.get('txId'))
        if not e: continue
        tot+=1; sol=float(t.get('valueNative') or 0)
        good=e[1]==t['side'] and e[2]==t['trader']['address'] and abs(e[3]-sol)<=max(0.05*sol,1e-4)
        ok+=good
        if not good and tot-ok<=3: print(' ROZNICA',t['venue'],'api',t['side'],t['trader']['address'][:6],round(sol,4),'| log',e[1],(e[2] or '')[:6],round(e[3],4))
print('zgodne z API pump.fun:',ok,'z',tot)
