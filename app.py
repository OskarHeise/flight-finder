import datetime as dt, itertools, json, sqlite3, threading, time, uuid, os, csv, io, urllib.request
from pathlib import Path
from dataclasses import asdict
from contextlib import asynccontextmanager, contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from bisect import bisect_left, bisect_right
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from primp import Client
from fast_flights import FlightQuery, create_query
from flight_source import parse_flights as parse, SourceResponseError
ROOT=Path(__file__).parent; DB=ROOT/'searches.sqlite3'; write_lock=threading.RLock(); network=threading.Lock(); last_call=0
WORKERS=3
REQUEST_INTERVAL=1.0
CACHE_TTL=1800
MAX_TASKS=30000
query_locks=[threading.Lock() for _ in range(128)]
# This standalone app uses direct connections; the host session's disabled proxy is not an app setting.
for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'): os.environ.pop(k,None)
@contextmanager
def db():
 c=sqlite3.connect(DB,timeout=30)
 try:
  c.execute('PRAGMA journal_mode=WAL')
  c.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,data TEXT)')
  c.execute('CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY,stamp REAL,data TEXT)')
  with c:yield c
 finally:c.close()
def save(j):
 with write_lock,db() as c:c.execute('INSERT OR REPLACE INTO jobs VALUES (?,?)',(j['id'],json.dumps(j)))
def load(i):
 with db() as c:r=c.execute('SELECT data FROM jobs WHERE id=?',(i,)).fetchone()
 if not r:raise ValueError('Ricerca inesistente')
 return json.loads(r[0])
def plan(p):
 p=dict(p)
 for field in ('origins','destinations'):
  p[field]=list(dict.fromkeys(x.strip().upper() for x in p.get(field,[])))
  if not p[field] or any(len(x)!=3 or not x.isascii() or not x.isalpha() for x in p[field]):raise ValueError('Seleziona codici IATA validi per partenza e arrivo')
 start=dt.date.fromisoformat(p['start']);end=dt.date.fromisoformat(p['end']);low=int(p['min']);high=int(p['max'])
 if start<dt.date.today() or end<start:raise ValueError('Controlla le date di partenza')
 if (end-start).days>365 or not 1<=low<=high<=90:raise ValueError('Massimo 366 date di partenza; soggiorno da 1 a 90 notti')
 count=len(p['origins'])*len(p['destinations'])*((end-start).days+1)*(1+(high-low+1)*(1+(len(p['destinations']) if p['openjaw'] else 1)*(len(p['origins']) if p['alternate'] else 1)) if p['roundtrip'] else 1)
 if count>MAX_TASKS:raise ValueError('Ricerca troppo ampia: riduci aeroporti, date o notti (massimo 30.000 richieste pianificate)')
 dates=[(start+dt.timedelta(days=n)).isoformat() for n in range((end-start).days+1)]; singles=set();rt=set()
 for o,d,day in itertools.product(p['origins'],p['destinations'],dates):
  if o==d:continue
  singles.add((o,d,day,''))
  if p['roundtrip']:
   for n in range(low,high+1):
    ret=(dt.date.fromisoformat(day)+dt.timedelta(days=n)).isoformat();rt.add((o,d,day,ret))
    for ro,rd in itertools.product(p['destinations'] if p['openjaw'] else [d],p['origins'] if p['alternate'] else [o]):
     if ro!=rd:singles.add((ro,rd,ret,''))
 if not singles:raise ValueError('Partenza e destinazione devono essere differenti')
 # Prioritize complete itineraries near the start of the selected window.
 tasks=singles|rt
 return p,sorted(tasks,key=lambda t:(t[2],bool(t[3]),t[0] not in p['origins'],t[0],t[1],t[3]))
def cache_key(t):
 return json.dumps(['flight-groups-v2',*t])

def query(t):
 # A striped lock coalesces identical in-flight queries across jobs.
 with query_locks[hash(tuple(t)) % len(query_locks)]:return fetch_query(t)

def fetch_query(t):
 global last_call
 key=cache_key(t)
 with db() as c:r=c.execute('SELECT stamp,data FROM cache WHERE key=?',(key,)).fetchone()
 if r and time.time()-r[0]<CACHE_TTL:return json.loads(r[1]),True
 with network:
  time.sleep(max(0,REQUEST_INTERVAL-(time.monotonic()-last_call)))
  last_call=time.monotonic()
 o,d,day,ret=t;legs=[FlightQuery(date=day,from_airport=o,to_airport=d)]
 if ret:legs.append(FlightQuery(date=ret,from_airport=d,to_airport=o))
 q=create_query(flights=legs,currency='EUR',language='en',trip='round-trip' if ret else 'one-way',hide_separate_and_self_transfer=True)
 try:
  res=Client(impersonate='chrome_145',timeout=40).get('https://www.google.com/travel/flights',params=q.params(),headers={'Cookie':'SOCS=CAI'})
  if res.status_code in (429,403) or 'unusual traffic' in res.text.lower():raise RuntimeError('Google ha limitato le richieste. Ricerca sospesa: riprova più tardi.')
  if res.status_code!=200:raise RuntimeError('Fonte non disponibile: HTTP '+str(res.status_code))
  html=res.text
  try:flights=parse(html)
  except SourceResponseError:raise
  except Exception as e:raise RuntimeError('Risposta Google non leggibile (consenso, blocco o formato cambiato). Nessun prezzo dedotto.') from e
  stamp=dt.datetime.now(dt.timezone.utc).isoformat();offers=[]
  for f in flights:
   if not isinstance(f.price,(int,float)) or f.price<=0 or not f.flights:continue
   segments=[asdict(s) for s in f.flights]
   if segments[0]['from_airport']['code']!=o or segments[-1]['to_airport']['code']!=d:continue
   departure=dt.date(*segments[0]['departure']['date']).isoformat()
   if departure!=day:continue
   offers.append(dict(price=f.price,airlines=f.airlines,segments=segments,origin=o,destination=d,date=day,return_date=ret,url=q.url(),found_at=stamp,stops=len(segments)-1,kind='roundtrip' if ret else 'oneway'))
  with db() as c:c.execute('INSERT OR REPLACE INTO cache VALUES (?,?,?)',(key,time.time(),json.dumps(offers)))
  return offers,False
 finally:pass

def combine(j):
 p=j['parameters'];single=[x for x in j['offers'] if x['kind']=='oneway'];results=[]
 if not p['roundtrip']:results=single
 else:
  results=[x for x in j['offers'] if x['kind']=='roundtrip']
  back={}
  for x in single:back.setdefault((x['origin'],x['destination']),[]).append(x)
  for key,items in back.items():
   items.sort(key=lambda x:x['date'])
   back[key]=([x['date'] for x in items],items)
  for a in single:
   if a['origin'] not in p['origins'] or a['destination'] not in p['destinations'] or not p['start']<=a['date']<=p['end']:continue
   for ro,rd in itertools.product(p['destinations'] if p['openjaw'] else [a['destination']],p['origins'] if p['alternate'] else [a['origin']]):
    days,items=back.get((ro,rd),([],[]))
    first=(dt.date.fromisoformat(a['date'])+dt.timedelta(days=int(p['min']))).isoformat()
    last=(dt.date.fromisoformat(a['date'])+dt.timedelta(days=int(p['max']))).isoformat()
    for b in items[bisect_left(days,first):bisect_right(days,last)]:
     nights=(dt.date.fromisoformat(b['date'])-dt.date.fromisoformat(a['date'])).days
     arrival=a['segments'][-1]['arrival']; departure=b['segments'][0]['departure']
     if not int(p['min'])<=nights<=int(p['max']):continue
     # Airports' local dates suffice here for stays >= 1 night in the same destination.
     if ro==a['destination'] and (departure['date'],departure['time'])<=(arrival['date'],arrival['time']):continue
     results.append(dict(kind='split',price=round(a['price']+b['price'],2),origin=a['origin'],destination=a['destination'],date=a['date'],return_date=b['date'],airlines=list(dict.fromkeys(a['airlines']+b['airlines'])),parts=[a,b],stops=max(a['stops'],b['stops']),found_at=min(a['found_at'],b['found_at'])))
 unique={}
 for x in results:
  key=json.dumps([x['kind'],x.get('segments',x.get('parts')),x['date'],x.get('return_date')],sort_keys=True)
  if key not in unique or x['price']<unique[key]['price']:unique[key]=x
 return sorted(unique.values(),key=lambda x:(x['price'],x['date']))
def run_task(i,index,task):
 try:
  if load(i)['status']!='running':return
  offers,cached=query(task)
  with write_lock:
   j=load(i)
   # Results from already started requests are preserved even after cancellation.
   if index not in j.setdefault('completed',list(range(j['done']))):
    j['completed'].append(index);j['offers'].extend(offers);j['done']=len(j['completed']);j['cached']+=int(cached)
   if j['status']=='running' and j['done']==len(j['tasks']):j['status']='complete'
   save(j)
 except Exception as e:
  with write_lock:
   j=load(i)
   if j['status']=='running':j['status']='blocked'
   j['error']=str(e);save(j)

def worker(stop):
 pending={}
 with ThreadPoolExecutor(max_workers=WORKERS) as pool:
  while not stop.is_set():
   pending={key:f for key,f in pending.items() if not f.done()}
   if len(pending)<WORKERS:
    with db() as c:jobs=[json.loads(r[0]) for r in c.execute('SELECT data FROM jobs')]
    for j in jobs:
     if j['status']!='running':continue
     completed=set(j.get('completed',range(j['done'])))
     for index,task in enumerate(j['tasks']):
      key=(j['id'],index)
      if index in completed or key in pending:continue
      pending[key]=pool.submit(run_task,j['id'],index,task)
      if len(pending)>=WORKERS:break
     if len(pending)>=WORKERS:break
   stop.wait(.1)

@asynccontextmanager
async def lifespan(app):
 with db() as c:
  for (raw,) in c.execute('SELECT data FROM jobs').fetchall():
   j=json.loads(raw)
   if j['status']=='running':
    j['status']='interrupted';c.execute('UPDATE jobs SET data=? WHERE id=?',(json.dumps(j),j['id']))
 stop=threading.Event();thread=threading.Thread(target=worker,args=(stop,),daemon=True);thread.start()
 try:yield
 finally:stop.set();thread.join(timeout=45)

app=FastAPI(lifespan=lifespan)

# Polling unchanged jobs reuses the expensive split-ticket combination and sort.
@lru_cache(maxsize=12)
def result_snapshot(database,i,done,direct):
 results=combine(load(i))
 if direct:results=[x for x in results if x['stops']==0 and x['kind']!='roundtrip']
 return results

def public(j,page=1,limit=30,direct=False):
 results=result_snapshot(str(DB),j['id'],j['done'],direct)
 elapsed=max(0,time.time()-j.get('started_at',time.time()))
 network_done=j['done']-j['cached']
 remaining=len(j['tasks'])-j['done']
 eta=round(remaining*elapsed/network_done) if network_done else None
 return {k:v for k,v in j.items() if k not in ('offers','tasks','completed')}|dict(total_tasks=len(j['tasks']),results=results[(page-1)*limit:page*limit],total_results=len(results),page=page,best_price=results[0]['price'] if results else None,elapsed_seconds=round(elapsed),eta_seconds=eta if j['status']=='running' else 0)
@app.get('/api/health')
def health():return {'ok':True,'source':'Google Flights · fast-flights 3.1.0'}
@app.get('/api/searches')
def history():
 with db() as c:jobs=[json.loads(r[0]) for r in c.execute('SELECT data FROM jobs ORDER BY rowid DESC LIMIT 20')]
 return [dict(id=j['id'],status=j['status'],parameters=j['parameters']) for j in jobs]
@app.post('/api/estimate')
def estimate(p:dict):
 try:
  p,ts=plan(p)
  with db() as c:keys={r[0] for r in c.execute('SELECT key FROM cache WHERE stamp>?',(time.time()-CACHE_TTL,))}
  cached=sum(cache_key(t) in keys for t in ts)
  return dict(tasks=len(ts),cached=cached,network_tasks=len(ts)-cached,minimum_seconds=round(max(0,len(ts)-cached-1)*REQUEST_INTERVAL),workers=WORKERS)
 except Exception as e:raise HTTPException(400,str(e))
@app.post('/api/searches')
def create(p:dict):
 try:p,ts=plan(p)
 except Exception as e:raise HTTPException(400,str(e))
 j=dict(id=uuid.uuid4().hex,parameters=p,tasks=ts,done=0,completed=[],started_at=time.time(),cached=0,status='running',offers=[],error=None);save(j);return public(j)
@app.get('/api/searches/{i}')
def get(i:str,page:int=1,direct:bool=False):
 try:
  if page<1:raise ValueError('Pagina non valida')
  return public(load(i),page=page,direct=direct)
 except ValueError as e:raise HTTPException(404,str(e))
@app.post('/api/searches/{i}/{action}')
def action(i:str,action:str):
 with write_lock:
  try:j=load(i)
  except ValueError as e:raise HTTPException(404,str(e))
  if action not in ('cancel','resume'):raise HTTPException(404,'Azione inesistente')
  if j['status']!='complete':
   j['status']='cancelled' if action=='cancel' else 'complete' if j['done']==len(j['tasks']) else 'running'
   j['error']=None;save(j)
 return public(j)
@app.get('/api/airports')
def airports():
 path=ROOT/'airports.json'
 if not path.exists():
  try:
   opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
   raw=opener.open('https://davidmegginson.github.io/ourairports-data/airports.csv',timeout=40).read().decode('utf-8-sig')
   rows=[dict(iata=r['iata_code'],name=r['name'],city=r['municipality'],lat=float(r['latitude_deg']),lon=float(r['longitude_deg'])) for r in csv.DictReader(io.StringIO(raw)) if len(r['iata_code'])==3 and r['scheduled_service']=='yes' and r['type']!='closed']
   path.write_text(json.dumps(rows),encoding='utf8')
  except Exception as e:raise HTTPException(503,'Catalogo non disponibile: '+str(e))
 return json.loads(path.read_text(encoding='utf8'))
@app.get('/')
def index():return FileResponse(ROOT/'index.html')
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
if __name__=='__main__':
 import uvicorn
 uvicorn.run(app,host='0.0.0.0',port=8010)
