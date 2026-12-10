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
 def test_no_results_with_trailing_widgets_and_flags_is_valid(self):
  # Observed on BGY->CUF (len=29, train suggestions at 28), CUF->BGA (len=32, flag at 31),
  # and TRN->CUF (len=32, both 28 and 31 populated).
  for extra in ({28: [['trains'], 14, [], '/search?q=trains']}, {31: 1}, {28: [['trains']], 31: 1}):
   data=payload('no-results-without-suggestions')
   data.extend([None]*(max(extra)+1-len(data)))
   for idx, val in extra.items():
    data[idx]=val
   with self.subTest(extra=sorted(extra)):
    self.assertEqual(parse_flights(html(data)),[])
 def test_incomplete_or_changed_empty_envelope_is_rejected(self):
  for index, value in [(1, []), (4, [[]]), (5, [[]]), (7, []), (17, []), (20, 0), (23, None)]:
   data=payload('no-results-without-suggestions');data[index]=value
   with self.subTest(index=index),self.assertRaises(SourceResponseError):
    parse_flights(html(data))
  # Non-empty price range or result summary slots on an otherwise empty envelope must fail.
  for index, value in [(25, [[None, 50]]), (26, [['FR', 'Ryanair']]), (30, [[None, 50], 'tok'])]:
   data=payload('no-results-without-suggestions')
   data.extend([None]*(index+1-len(data)))
   data[index]=value
   with self.subTest(index=index),self.assertRaises(SourceResponseError):
    parse_flights(html(data))
  with_price_range=payload('no-results-without-suggestions')
  with_price_range[7][0]=[[None, 50], [None, 120]]
  with self.assertRaises(SourceResponseError):
   parse_flights(html(with_price_range))
 def test_unpriced_flight_rows_are_skipped_without_failing_valid_offers(self):
  # Observed live on TRN->KRK when Google includes 'Price unavailable' rows (k[1] == [[], token]).
  for unpriced in ([[], 'tok'], [None, 'tok'], [[None], 'tok'], [[None, None], 'tok'], [], None):
   data=payload('flight-groups')
   row=copy.deepcopy(data[3][0][0])
   row[1]=unpriced
   data[3][0].append(row)
   with self.subTest(unpriced=unpriced):
    flights=parse_flights(html(data))
    self.assertEqual(len(flights),2)
    self.assertEqual({x.price for x in flights},{338,189})
 def test_all_unpriced_flight_rows_return_empty_list(self):
  data=payload('flight-groups')
  data[2]=None
  data[3][0][0][1]=[[], 'tok']
  self.assertEqual(parse_flights(html(data)),[])
 def test_unrecognized_price_schema_is_rejected(self):
  for bad_price in ([[{'eur': 200}], 'tok'], [['EUR', '200'], 'tok'], '200'):
   data=payload('flight-groups')
   data[3][0][0][1]=bad_price
   with self.subTest(bad_price=bad_price),self.assertRaises(SourceResponseError):
    parse_flights(html(data))
 def test_missing_optional_metadata_carbon_and_aircraft_still_parses(self):
  data=payload('flight-groups')
  data[7][1]=[[['ONEWORLD', 'Oneworld']]]  # Missing airlines metadata list
  data[2][0][0][0][22]=None                # Missing carbon extras
  data[2][0][0][0][2][0][17]=None          # Missing plane_type (e.g. rail/bus leg)
  data[2][0][0][0][2][0][11]=None          # Missing duration
  flights=parse_flights(html(data))
  self.assertEqual(len(flights),2)
  self.assertEqual({x.price for x in flights},{338,189})
 def test_callback_error_is_not_an_empty_search(self):
  text=html(payload('no-results')).replace('sideChannel: {}','errorHasStatus: true, sideChannel: {}')
  with self.assertRaises(SourceResponseError):parse_flights(text)
 def test_top_and_other_flight_groups_both_included(self):
  flights=parse_flights(html(payload('flight-groups')))
  self.assertEqual(len(flights),2);self.assertEqual({x.price for x in flights},{338,189})
 def test_callback_identifies_search_script_without_css_class(self):
  decoy='<script>AF_initDataCallback({key:"ds:0", data:[], sideChannel:{}})</script>'
  page=html(payload('flight-groups')).replace('<script class="ds:1">',decoy+'<script nonce="nonce">')
  self.assertEqual({x.price for x in parse_flights(page)},{338,189})
  with self.assertRaises(SourceResponseError):
   parse_flights(page.replace('key: "ds:1"', 'key: "ds:10"'))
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
