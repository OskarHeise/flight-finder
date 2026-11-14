import concurrent.futures, json, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
import app
import test_engine

class PerformanceTests(unittest.TestCase):
 def setUp(self):
  Path('.runtime').mkdir(exist_ok=True)
  self.old=app.DB;app.DB=Path('.runtime')/('test-'+app.uuid.uuid4().hex+'.sqlite3');app.result_snapshot.cache_clear()
  day=(app.dt.date.today()+app.dt.timedelta(days=30)).isoformat()
  self.p=dict(origins=['VCE'],destinations=['BCN'],start=day,end=day,min=3,max=5,roundtrip=True,alternate=False,openjaw=False)
 def tearDown(self):
  test_db=app.DB;app.result_snapshot.cache_clear();app.DB=self.old
  for suffix in ('','-wal','-shm'):Path(str(test_db)+suffix).unlink(missing_ok=True)
 def test_estimate_includes_warm_cache(self):
  _,tasks=app.plan(self.p)
  with app.db() as c:c.execute('INSERT INTO cache VALUES (?,?,?)',(app.cache_key(tasks[0]),time.time(),'[]'))
  e=app.estimate(self.p);self.assertEqual(e['cached'],1);self.assertEqual(e['network_tasks'],len(tasks)-1)
 def test_repeated_poll_combines_once(self):
  j=app.create(self.p)
  app.result_snapshot.cache_clear()
  with patch.object(app,'combine',wraps=app.combine) as combine:
   app.get(j['id']);app.get(j['id']);self.assertEqual(combine.call_count,1)
 def test_out_of_order_completion_is_preserved(self):
  i=app.create(self.p)['id'];j=app.load(i)
  with patch.object(app,'query',return_value=([],False)):
   app.run_task(i,2,j['tasks'][2]);app.run_task(i,0,j['tasks'][0]);app.run_task(i,2,j['tasks'][2])
  j=app.load(i);self.assertEqual(j['done'],2);self.assertEqual(set(j['completed']),{0,2})
 def test_cancelled_task_not_started(self):
  i=app.create(self.p)['id'];app.action(i,'cancel')
  with patch.object(app,'query') as q:app.run_task(i,0,app.load(i)['tasks'][0]);q.assert_not_called()
 def test_running_request_result_preserved_after_cancel(self):
  i=app.create(self.p)['id'];task=app.load(i)['tasks'][0]
  def fake(task):app.action(i,'cancel');return [],False
  with patch.object(app,'query',side_effect=fake):app.run_task(i,0,task)
  j=app.load(i);self.assertEqual(j['status'],'cancelled');self.assertEqual(j['done'],1)
 def test_worker_overlaps_requests_and_completes(self):
  i=app.create(self.p)['id'];stop=threading.Event();active=0;peak=0;lock=threading.Lock()
  def fake(task):
   nonlocal active,peak
   with lock:active+=1;peak=max(peak,active)
   time.sleep(.12)
   with lock:active-=1
   return [],False
  with patch.object(app,'query',side_effect=fake):
   thread=threading.Thread(target=app.worker,args=(stop,));thread.start()
   try:
    end=time.monotonic()+5
    while app.load(i)['status']=='running' and time.monotonic()<end:time.sleep(.03)
   finally:stop.set();thread.join(5)
  self.assertEqual(app.load(i)['status'],'complete');self.assertEqual(peak,app.WORKERS)
 def test_identical_queries_coalesced(self):
  calls=0
  def fake(task):
   nonlocal calls
   key=app.cache_key(task)
   with app.db() as c:r=c.execute('SELECT data FROM cache WHERE key=?',(key,)).fetchone()
   if r:return [],True
   calls+=1;time.sleep(.08)
   with app.db() as c:c.execute('INSERT INTO cache VALUES (?,?,?)',(key,time.time(),'[]'))
   return [],False
  with patch.object(app,'fetch_query',side_effect=fake),concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
   results=list(pool.map(app.query,[('VCE','BCN',self.p['start'],'')]*3))
  self.assertEqual(calls,1);self.assertEqual(sum(x[1] for x in results),2)
 def test_failure_pauses_without_advancing(self):
  i=app.create(self.p)['id']
  with patch.object(app,'query',side_effect=RuntimeError('HTTP 429')):app.run_task(i,0,app.load(i)['tasks'][0])
  j=app.load(i);self.assertEqual(j['status'],'blocked');self.assertEqual(j['done'],0)
  app.action(i,'resume');self.assertEqual(app.load(i)['status'],'running')
 def test_expired_cache_excluded_from_estimate(self):
  _,tasks=app.plan(self.p)
  with app.db() as c:c.execute('INSERT INTO cache VALUES (?,?,?)',(app.cache_key(tasks[0]),time.time()-app.CACHE_TTL-1,'[]'))
  self.assertEqual(app.estimate(self.p)['cached'],0)
 def test_direct_filter_excludes_unverified_return(self):
  i=app.create(self.p)['id'];j=app.load(i)
  x=test_engine.EngineTests().offer('VCE','BCN',self.p['start'],50);x.update(kind='roundtrip',return_date=self.p['start'])
  j['offers']=[x];j['done']=1;app.save(j)
  self.assertEqual(app.get(i,direct=True)['total_results'],0)
 def test_resume_after_final_inflight_request_marks_complete(self):
  i=app.create(self.p)['id'];j=app.load(i);j['status']='cancelled';j['done']=len(j['tasks']);app.save(j)
  self.assertEqual(app.action(i,'resume')['status'],'complete')
 def test_planning_bound_is_explicit(self):
  self.p.update(origins=['VCE']*1,destinations=['BCN','MAD','CDG','LHR'],end=(app.dt.date.fromisoformat(self.p['start'])+app.dt.timedelta(days=365)).isoformat(),min=1,max=90)
  with self.assertRaisesRegex(ValueError,'troppo ampia'):app.plan(self.p)

if __name__=='__main__':unittest.main()
