"""Deterministic local benchmark: no requests to Google, no fabricated app prices."""
import datetime as dt
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
import app
import test_engine

def requests(parallel):
 lock=threading.Lock();last=0
 def task(_):
  nonlocal last
  with lock:
   time.sleep(max(0,.03-(time.perf_counter()-last)));last=time.perf_counter()
  time.sleep(.1)
 start=time.perf_counter()
 if parallel:
  with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(task,range(12)))
 else:
  for i in range(12):
   time.sleep(.09 if i else 0);time.sleep(.1)
 return time.perf_counter()-start

def main():
 serial=requests(False);parallel=requests(True)
 print(f'Simulated requests (latency 100 ms; pacing scaled 3:1): {serial:.3f}s serial, {parallel:.3f}s concurrent; {serial/parallel:.1f}x')
 Path('.runtime').mkdir(exist_ok=True)
 old=app.DB;app.DB=Path('.runtime/benchmark.sqlite3')
 try:
  start=dt.date.today()+dt.timedelta(days=30)
  p=dict(origins=['VCE'],destinations=['BCN'],start=start.isoformat(),end=(start+dt.timedelta(days=29)).isoformat(),min=3,max=7,roundtrip=True,alternate=False,openjaw=False)
  i=app.create(p)['id'];j=app.load(i);offers=[]
  for day in range(37):
   for variant in range(5):
    for o,d in [('VCE','BCN'),('BCN','VCE')]:
     x=test_engine.EngineTests().offer(o,d,(start+dt.timedelta(days=day)).isoformat(),40+variant)
     x['segments'][0]['departure']['time']=[10,variant];offers.append(x)
  j['offers']=offers;j['done']=len(j['tasks']);app.save(j)
  start=time.perf_counter()
  for _ in range(10):app.combine(j)
  baseline=time.perf_counter()-start
  app.public(j);start=time.perf_counter()
  for _ in range(10):app.public(j)
  cached=time.perf_counter()-start
  print(f'10 repeated result reads ({len(offers)} fixture offers): {baseline:.3f}s recomputed, {cached:.6f}s cached; {baseline/cached:.0f}x; results={app.public(j)["total_results"]}')
 finally:
  app.result_snapshot.cache_clear();file=app.DB;app.DB=old
  for suffix in ('','-wal','-shm'):Path(str(file)+suffix).unlink(missing_ok=True)
if __name__=='__main__':main()
