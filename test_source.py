import copy,json,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import app
from flight_source import parse_flights,SourceResponseError

FIXTURES=Path(__file__).parent/'tests'/'fixtures'
def payload(name):return json.loads((FIXTURES/(name+'.json')).read_text(encoding='utf8'))
def html(data):return '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'+json.dumps(data)+', sideChannel: {}});</script></html>'

class SourceTests(unittest.TestCase):
 def setUp(self):
  Path('.runtime').mkdir(exist_ok=True);self.old=app.DB;app.DB=Path('.runtime')/('source-'+app.uuid.uuid4().hex+'.sqlite3');app.clear_result_cache()
 def tearDown(self):
  file=app.DB;app.DB=self.old;app.clear_result_cache()
  for suffix in ('','-wal','-shm'):Path(str(file)+suffix).unlink(missing_ok=True)
 def test_no_result_suggestions_are_valid_empty_search(self):
  self.assertEqual(parse_flights(html(payload('no-results'))),[])
 def test_no_results_without_nearby_suggestions_is_valid(self):
  data=payload('no-results-without-suggestions')
  self.assertEqual(parse_flights(html(data)),[])
  data[1].append(list(reversed(data[1][0])))
  self.assertEqual(parse_flights(html(data)),[])
 def test_incomplete_or_changed_empty_envelope_is_rejected(self):
  for index, value in [(1, []), (7, []), (17, []), (20, 0), (23, None)]:
   data=payload('no-results-without-suggestions');data[index]=value
   with self.subTest(index=index),self.assertRaises(SourceResponseError):
    parse_flights(html(data))
 def test_callback_error_is_not_an_empty_search(self):
  text=html(payload('no-results')).replace('sideChannel: {}','errorHasStatus: true, sideChannel: {}')
  with self.assertRaises(SourceResponseError):parse_flights(text)
 def test_top_and_other_flight_groups_both_included(self):
  flights=parse_flights(html(payload('flight-groups')))
  self.assertEqual(len(flights),2);self.assertEqual({x.price for x in flights},{338,189})
 def test_top_only_results_are_not_dropped(self):
  data=payload('flight-groups');data[3]=None
  self.assertEqual(parse_flights(html(data))[0].price,338)
 def test_other_only_results_supported(self):
  data=payload('flight-groups');data[2]=None
  self.assertEqual(parse_flights(html(data))[0].price,189)
 def test_overlapping_groups_deduplicated(self):
  data=payload('flight-groups');data[3][0]+=copy.deepcopy(data[2][0])
  self.assertEqual(len(parse_flights(html(data))),2)
 def test_unknown_empty_response_is_not_no_flights(self):
  data=payload('no-results');data[6]=None
  with self.assertRaises(SourceResponseError):parse_flights(html(data))
 def test_consent_and_captcha_are_not_no_flights(self):
  for text in ['<html>Before you continue to Google</html>','<html>unusual traffic</html>']:
   with self.subTest(text=text),self.assertRaises(SourceResponseError):parse_flights(text)
 def test_broken_payload_is_not_no_flights(self):
  for data in [None,[],[None]*8]:
   with self.subTest(data=data),self.assertRaises(SourceResponseError):parse_flights(html(data))
 def test_empty_search_is_cached_and_task_completes(self):
  task=('TSF','BCN','2026-11-14','');i=app.uuid.uuid4().hex
  app.save(dict(id=i,tasks=[task],parameters=dict(roundtrip=False),done=0,cached=0,completed=[],status='running',offers=[],error=None))
  response=SimpleNamespace(status_code=200,text=html(payload('no-results')))
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=response
   app.run_task(i,0,task)
   self.assertEqual(app.query(task),([],True));self.assertEqual(client.return_value.get.call_count,1)
  job=app.load(i);self.assertEqual(job['status'],'complete');self.assertEqual(job['done'],1);self.assertIsNone(job['error'])
 def test_no_suggestions_does_not_block_the_following_route(self):
  tasks=[('BGY','BGA','2027-01-10',''),('VCE','BCN','2026-11-14','')]
  i=app.uuid.uuid4().hex
  app.save(dict(id=i,tasks=tasks,parameters=dict(roundtrip=False),done=0,cached=0,completed=[],status='running',offers=[],error=None))
  responses=[SimpleNamespace(status_code=200,text=html(payload(name))) for name in ('no-results-without-suggestions','flight-groups')]
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.side_effect=responses
   app.run_task(i,0,tasks[0])
   first=app.load(i)
   self.assertEqual((first['status'],first['done']),('running',1))
   self.assertEqual(app.query(tasks[0]),([],True))
   app.run_task(i,1,tasks[1])
  last=app.load(i)
  self.assertEqual((last['status'],last['done']),('complete',2))
  self.assertEqual(len(last['offers']),2)
 def test_unreadable_response_not_cached(self):
  response=SimpleNamespace(status_code=200,text='<html>Consent required</html>')
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=response
   with self.assertRaises(SourceResponseError):app.query(('TSF','BCN','2026-11-14',''))
  with app.db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM cache').fetchone()[0],0)
 def test_rate_limit_still_stops_search(self):
  response=SimpleNamespace(status_code=429,text='Too many requests')
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=response
   with self.assertRaisesRegex(RuntimeError,'limitato'):app.query(('VCE','BCN','2026-11-14',''))

if __name__=='__main__':unittest.main()
