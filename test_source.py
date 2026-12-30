import base64,copy,datetime as dt,email.utils,json,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import app
from flight_source import (
    MultiAirportQuery,
    OUTCOME_CALLBACK_ERROR,
    OUTCOME_CONFIRMED_EMPTY,
    OUTCOME_INCOMPLETE_PAGE,
    OUTCOME_PARTIAL_READABLE,
    OUTCOME_RESTRICTION,
    OUTCOME_UNKNOWN_SCHEMA,
    OUTCOME_UNPRICED_FLIGHTS,
    OUTCOME_VERIFIED_OFFERS,
    SourceResponseError,
    _encode_varint,
    _no_results_marker,
    create_multi_query,
    parse_flights,
    parse_flights_outcome,
)

FIXTURES=Path(__file__).parent/'tests'/'fixtures'
def payload(name):return json.loads((FIXTURES/(name+'.json')).read_text(encoding='utf8'))
def html(data):return '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'+json.dumps(data)+', sideChannel: {}});</script></html>'

class SourceTests(unittest.TestCase):
 def setUp(self):
  Path('.runtime').mkdir(exist_ok=True);self.old=app.DB;app.DB=Path('.runtime')/('source-'+app.uuid.uuid4().hex+'.sqlite3');app.clear_result_cache()
  self.enterContext(patch.object(app,'current_date',return_value=dt.date(2026,6,1)))
  self.enterContext(patch.object(app,'source_pause_until',0));self.enterContext(patch.object(app,'source_recovery_until',0));self.enterContext(patch.object(app,'last_call',None))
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
  response=SimpleNamespace(status_code=429,text='Too many requests',headers={'Retry-After':'180'})
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=response
   with self.assertRaisesRegex(RuntimeError,'limitato'):app.query(('VCE','BCN','2026-11-14',''))
  self.assertGreater(app.source_pause_until - app.time.monotonic(), 179)

 def test_verification_redirect_stops_search_after_one_request(self):
  response=SimpleNamespace(status_code=200,url='https://www.google.com/sgsync',text='',headers={})
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=response
   with self.assertRaises(RuntimeError) as failure:
    app.query(('VCE','BCN','2026-11-14',''))
   self.assertEqual(failure.exception.diagnostic.code,'traffic_verification')
   self.assertEqual(client.return_value.get.call_count,1)
  self.assertGreater(app.source_pause_until,app.time.monotonic())

 def test_all_eight_outcome_categories_and_sanitized_diagnostics(self):
  secret_token='CjRIXy1HcmVnM3c0bm9BSUZDaVFCRy0tLS0tLS0tLXdmZ2wxOEFBQUFBR3I0UFVNS2o3MDZBEgVGUjg3ORoLCIaIAhACGgNFVVI4HXCGowI='
  # 1. verified_offers
  r1=parse_flights_outcome(html(payload('flight-groups')),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r1.outcome,OUTCOME_VERIFIED_OFFERS)
  self.assertEqual(len(r1.flights),2)
  self.assertFalse(r1.confirmed_empty)
  # 2. confirmed_empty
  r2=parse_flights_outcome(html(payload('no-results')),expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r2.outcome,OUTCOME_CONFIRMED_EMPTY)
  self.assertTrue(r2.confirmed_empty)
  # 3. unpriced_flights
  unpriced_data=payload('flight-groups');unpriced_data[2]=None;unpriced_data[3][0][0][1]=[[],secret_token]
  r3=parse_flights_outcome(html(unpriced_data),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r3.outcome,OUTCOME_UNPRICED_FLIGHTS)
  self.assertEqual(r3.flights,[])
  self.assertEqual(r3.unpriced_count,1)
  self.assertFalse(r3.confirmed_empty)
  # 4. partial_readable (group 2 valid, group 3 bad price schema)
  partial_data=payload('flight-groups');partial_data[3][0][0][1]=[['EUR','200'],secret_token]
  r4=parse_flights_outcome(html(partial_data),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=2)
  self.assertEqual(r4.outcome,OUTCOME_PARTIAL_READABLE)
  self.assertEqual(len(r4.flights),1)
  self.assertEqual(r4.flights[0].price,338)
  self.assertEqual(r4.diagnostic.attempt,2)
  self.assertEqual(r4.diagnostic.key,('VCE','BCN','2026-11-14',''))
  self.assertTrue(r4.diagnostic.fields)
  # 5. unknown_schema (all groups unreadable)
  bad_all=payload('flight-groups');bad_all[2]='corrupt-group';bad_all[3]='corrupt-group'
  r5=parse_flights_outcome(html(bad_all),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r5.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r5.flights,[])
  # 6. incomplete_page
  r6=parse_flights_outcome('<html><title>Google Flights</title></html>',expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r6.outcome,OUTCOME_INCOMPLETE_PAGE)
  # 7. callback_error
  cb_html=html(payload('no-results')).replace('sideChannel: {}','errorHasStatus: true, sideChannel: {}')
  r7=parse_flights_outcome(cb_html,expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r7.outcome,OUTCOME_CALLBACK_ERROR)
  # 8. restriction (verification and consent)
  r8a=parse_flights_outcome('<html><title>Verifying...</title><script>SOCS=CAI</script></html>',expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  r8b=parse_flights_outcome('<html>Before you continue to Google</html>',expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14',attempt=1)
  self.assertEqual(r8a.outcome,OUTCOME_RESTRICTION)
  self.assertEqual(r8b.outcome,OUTCOME_RESTRICTION)
  # Structured diagnostics never leak HTML, cookies, or provider tokens.
  for res in (r1,r2,r3,r4,r5,r6,r7,r8a,r8b):
   serialized=json.dumps(res.diagnostic.to_dict())
   self.assertNotIn('<html',serialized.lower())
   self.assertNotIn('<script',serialized.lower())
   self.assertNotIn('SOCS',serialized)
   self.assertNotIn(secret_token,serialized)
   self.assertNotIn('CAISA0VV',serialized)

 def test_mixed_group_partial_readable_preserves_offer_defers_key_and_continues(self):
  partial_data=payload('flight-groups')
  partial_data[3]='unexpected-group-shape'
  valid_empty=payload('no-results')
  tasks=[('VCE','BCN','2026-11-14',''),('TSF','BCN','2026-11-14','')]
  sid=app.uuid.uuid4().hex
  app.save(dict(id=sid,tasks=tasks,parameters=dict(roundtrip=False,origins=['VCE','TSF'],destinations=['BCN'],start='2026-11-14',end='2026-11-14'),done=0,cached=0,completed=[],status='running',offers=[],error=None))
  with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.side_effect=[
    SimpleNamespace(status_code=200,url='',text=html(partial_data)),
    SimpleNamespace(status_code=200,url='',text=html(valid_empty)),
   ]
   app.run_task(sid,0,tasks[0])
   mid=app.public(sid)
   self.assertEqual(mid['status'],'running')
   self.assertEqual(mid['done'],0)
   self.assertEqual(mid['deferred_tasks'],1)
   self.assertEqual(mid['pending_tasks'],1)
   self.assertEqual(mid['total_results'],1)
   self.assertEqual(mid['best_price'],338)
   self.assertEqual(mid['http_requests'],1)
   # Partial response must NOT be cached.
   with app.db() as c:
    self.assertIsNone(c.execute('SELECT 1 FROM cache WHERE key=?',(app.cache_key(tasks[0]),)).fetchone())
   # Second key still succeeds without being blocked by the isolated partial key.
   app.run_task(sid,1,tasks[1])
  final=app.public(sid)
  self.assertEqual(final['verified_tasks'],1)
  self.assertEqual(final['deferred_tasks'],1)
  self.assertEqual(final['pending_tasks'],0)
  self.assertEqual(final['total_results'],1)
  self.assertEqual(final['http_requests'],2)

 def test_route_and_date_coherence_validation_blocks_false_confirmed_empty(self):
  # Wrong origin/destination in empty payload -> route_mismatch, not confirmed_empty.
  r_wrong_route=parse_flights_outcome(html(payload('no-results')),expected_origin='MXP',expected_destination='PFO',expected_date='2027-02-18')
  self.assertEqual(r_wrong_route.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r_wrong_route.diagnostic.code,'route_mismatch')
  self.assertFalse(r_wrong_route.confirmed_empty)
  # One-way receiving 2-leg route context -> route_leg_count_mismatch.
  two_leg=payload('no-results');two_leg[1]=[['TSF','BCN'],['BCN','TSF']]
  r_legs=parse_flights_outcome(html(two_leg),expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(r_legs.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r_legs.diagnostic.code,'route_leg_count_mismatch')
  # Wrong date in route context -> date_mismatch.
  dated=payload('no-results');dated[1]=[['TSF','BCN','2026-11-15']]
  r_date=parse_flights_outcome(html(dated),expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(r_date.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r_date.diagnostic.code,'date_mismatch')
  # Doubtful empty route context without recognizable IATA codes -> never confirmed_empty.
  doubtful=payload('no-results');doubtful[1]=[[[['']], [['']]]]
  r_doubt=parse_flights_outcome(html(doubtful),expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(r_doubt.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertFalse(r_doubt.confirmed_empty)
  # Flight payload whose flights are all for a different date -> flight_route_or_date_mismatch, never cached as empty.
  r_fdate=parse_flights_outcome(html(payload('flight-groups')),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-15')
  self.assertEqual(r_fdate.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r_fdate.diagnostic.code,'flight_route_or_date_mismatch')
  self.assertFalse(r_fdate.confirmed_empty)

 def test_legacy_empty_cache_reused_without_invalidation_and_never_prunes_returns(self):
  p={'origins':['TSF'],'destinations':['BCN'],'start':'2026-11-14','end':'2026-11-14','min':3,'max':3,'roundtrip':True,'split_only':True,'openjaw':False,'alternate':False}
  sid=app.create(p)['id']
  doc=app.load(sid)
  out_task=('TSF','BCN','2026-11-14','')
  ret_task=('BCN','TSF','2026-11-17','')
  self.assertEqual(set(doc['tasks']),{out_task,ret_task})
  # Seed legacy 3-column cache row '[]' WITHOUT cache_meta provenance.
  with app.db() as conn:
   conn.execute('INSERT INTO cache VALUES (?, ?, ?)',(app.cache_key(out_task),time.time(),'[]'))
   net=list(app._next_tasks(conn,sid,[]))
  # Legacy cache hit WAS consumed (no invalidation), and return leg MUST NOT be pruned!
  after=app.public(sid)
  self.assertEqual(after['cached'],1)
  self.assertEqual(after['verified_tasks'],1)
  self.assertEqual(after['superfluous_tasks'],0)
  self.assertEqual([t for _,t in net],[ret_task])

 def test_429_and_503_numeric_and_http_date_retry_after_persist_across_restart(self):
  now_wall=time.time()
  future_http_date=email.utils.format_datetime(dt.datetime.fromtimestamp(now_wall+95,tz=dt.timezone.utc),usegmt=True)
  cases=[
   (429,{'Retry-After':'150'},145,'rate_limit_429','provider_retry_after'),
   (503,{'Retry-After':'45'},40,'http_503','provider_retry_after'),
   (503,{'Retry-After':future_http_date},85,'http_503','provider_retry_after'),
  ]
  for status_code,headers,min_wait,expected_code,expected_src in cases:
   with self.subTest(status_code=status_code,headers=headers):
    app.source_pause_until=0.0;app.source_recovery_until=0.0
    sid=app.create({'origins':['TSF'],'destinations':['BCN'],'start':'2026-11-14','end':'2026-11-14','roundtrip':False})['id']
    task=app.load(sid)['tasks'][0]
    with patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
     client.return_value.get.return_value=SimpleNamespace(status_code=status_code,url='',text='',headers=headers)
     app.run_task(sid,0,task)
    blocked=app.public(sid)
    self.assertEqual(blocked['status'],'blocked')
    self.assertEqual(blocked['block_code'],expected_code)
    self.assertEqual(blocked['source_wait_source'],expected_src)
    self.assertGreaterEqual(blocked['source_wait_seconds'],min_wait)
    # Simulate process restart: wipe in-memory globals and restore from SQLite.
    app.source_pause_until=0.0;app.source_recovery_until=0.0;app.source_pause_code=None;app.source_pause_reason=None
    restored=app.restore_source_state(force=True)
    self.assertGreaterEqual(restored['remaining'],min_wait)
    self.assertEqual(restored['code'],expected_code)
    after_restart=app.public(sid)
    self.assertGreaterEqual(after_restart['source_wait_seconds'],min_wait)
    self.assertEqual(after_restart['source_wait_source'],expected_src)

 def test_custom_parse_monkeypatch_contract_preserved(self):
  sid=app.create({'origins':['TSF'],'destinations':['BCN'],'start':'2026-11-14','end':'2026-11-14','roundtrip':False})['id']
  task=app.load(sid)['tasks'][0]
  with patch.object(app,'parse',return_value=[]) as custom_parse,patch.object(app,'Client') as client,patch.object(app,'REQUEST_INTERVAL',0):
   client.return_value.get.return_value=SimpleNamespace(status_code=200,url='',text='<html>custom</html>')
   app.run_task(sid,0,task)
   custom_parse.assert_called_once_with('<html>custom</html>')
  self.assertEqual(app.load_meta(sid)['status'],'complete')

 def test_create_multi_query_validation_normalization_and_url_encoding(self):
  # Single 1x1 leg stays byte-for-byte identical to fast_flights.create_query even with whitespace/case/dupes.
  q1=create_multi_query([('2026-11-14',(' vce ','VCE'),('bcn',))],roundtrip=False)
  ref=app.create_query(
   flights=[app.FlightQuery(date='2026-11-14',from_airport='VCE',to_airport='BCN')],
   currency='EUR',language='en',trip='one-way',hide_separate_and_self_transfer=True,
  )
  self.assertEqual(q1.params()['tfs'],ref.params()['tfs'])
  # Multi-airport URL percent-encodes +, /, and = so Google never decodes + as a space.
  crafted=MultiAirportQuery(tfs='ab+cd/ef==',language='en',currency='EUR')
  self.assertNotIn('+',crafted.url())
  self.assertIn('%2B',crafted.url())
  self.assertEqual(parse_qs(urlsplit(crafted.url()).query)['tfs'][0],'ab+cd/ef==')
  # Normalization & deduplication for multi-airport legs.
  qm=create_multi_query([('2026-11-14',(' mxp ','lin','MXP'),('sjj','omo'))],roundtrip=False)
  qm_clean=create_multi_query([('2026-11-14',('MXP','LIN'),('SJJ','OMO'))],roundtrip=False)
  self.assertEqual(qm.tfs,qm_clean.tfs)
  self.assertEqual(parse_qs(urlsplit(qm.url()).query)['tfs'][0],qm.tfs)
  # Invalid inputs rejected cleanly.
  for bad_legs in ([], [('2026-11-14',(),('BCN',))], [('2026-11-14',('VCE',),())], [('2026-11-14',('BAD1',),('BCN',))], [('2026-02-30',('VCE',),('BCN',))]):
   with self.subTest(bad_legs=bad_legs),self.assertRaises(ValueError):
    create_multi_query(bad_legs)
  with self.assertRaises(ValueError):
   _encode_varint(-1)
  with self.assertRaises(ValueError):
   _encode_varint(True)

 def test_callback_variants_reordered_properties_function_data_and_leading_error_status(self):
  fg_json=json.dumps(payload('flight-groups'))
  # Reordered properties without CSS class.
  reordered=f'<html><script>AF_initDataCallback({{hash: "5", key: "ds:1", data:{fg_json}, sideChannel: {{}}}});</script></html>'
  self.assertEqual({x.price for x in parse_flights(reordered)},{338,189})
  # data: function(){return [...]} callback shape.
  fn_wrapped=f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1",data:function(){{return {fg_json}}},sideChannel:{{}}}});</script></html>'
  self.assertEqual({x.price for x in parse_flights(fn_wrapped)},{338,189})
  # errorHasStatus: true BEFORE data: must still be detected as OUTCOME_CALLBACK_ERROR.
  leading_err=f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1",errorHasStatus:true,data:{json.dumps(payload("no-results"))},sideChannel:{{}}}});</script></html>'
  r_err=parse_flights_outcome(leading_err,expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(r_err.outcome,OUTCOME_CALLBACK_ERROR)
  # Earlier string property containing "data:" must not hijack extraction.
  tricky=f'<html><script class="ds:1">AF_initDataCallback({{key:"ds:1",hash:"meta data: fake",data:{fg_json},sideChannel:{{}}}});</script></html>'
  self.assertEqual({x.price for x in parse_flights(tricky)},{338,189})

 def test_extract_codes_ignores_three_letter_display_names(self):
  data=payload('no-results-without-suggestions')
  data[1]=[[[[['',0],'Rio']],[[['',0],'Air']]]]
  res=parse_flights_outcome(html(data),expected_origin='RIO',expected_destination='AIR',expected_date='2026-11-14')
  self.assertEqual(res.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertFalse(res.confirmed_empty)
  # Valid codes with 3-letter names only match the actual IATA codes, never the display names.
  data2=payload('no-results-without-suggestions')
  data2[1]=[[[[['BGY',0],'Rio']],[[['BGA',0],'Air']]]]
  r_mismatch=parse_flights_outcome(html(data2),expected_origin='RIO',expected_destination='AIR',expected_date='2026-11-14')
  self.assertEqual(r_mismatch.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(r_mismatch.diagnostic.code,'route_mismatch')
  r_match=parse_flights_outcome(html(data2),expected_origin='BGY',expected_destination='BGA',expected_date='2026-11-14')
  self.assertEqual(r_match.outcome,OUTCOME_CONFIRMED_EMPTY)

 def test_shifted_flight_group_with_null_slot_zero_is_not_confirmed_empty(self):
  data=payload('flight-groups')
  data[2]=[None,[data[2][0][0]]]
  data[3]=None
  res=parse_flights_outcome(html(data),expected_origin='VCE',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(res.outcome,OUTCOME_UNKNOWN_SCHEMA)
  self.assertEqual(res.diagnostic.code,'unknown_flight_group')
  self.assertFalse(res.confirmed_empty)

 def test_no_results_marker_urlsafe_base64_and_deep_nesting(self):
  # Craft payload whose base64 encoding uses URL-safe '-' and '_'.
  raw=b'\xfb\xffnoresults|agg|nearby'
  urlsafe_tok=base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
  self.assertTrue('-' in urlsafe_tok or '_' in urlsafe_tok)
  data=payload('no-results')
  data[6]=[urlsafe_tok]
  res=parse_flights_outcome(html(data),expected_origin='TSF',expected_destination='BCN',expected_date='2026-11-14')
  self.assertEqual(res.outcome,OUTCOME_CONFIRMED_EMPTY)
  self.assertEqual(res.diagnostic.code,'confirmed_empty_marker')
  # Deeply nested list returns False safely without RecursionError.
  nested='bm9yZXN1bHRzfA=='
  for _ in range(30):
   nested=[nested]
  self.assertFalse(_no_results_marker(nested))

 def test_italian_consent_deterministic_set_keys_carbon_guard_and_none_html(self):
  r_it=parse_flights_outcome('<html><body>Prima di continuare su Google</body></html>')
  self.assertEqual(r_it.outcome,OUTCOME_RESTRICTION)
  self.assertEqual(r_it.diagnostic.code,'consent_required')
  r_none=parse_flights_outcome(None)
  self.assertEqual(r_none.outcome,OUTCOME_INCOMPLETE_PAGE)
  # Unordered sets produce deterministic sorted diagnostic keys.
  r_set=parse_flights_outcome(
   html(payload('flight-groups')),
   expected_origins={'vce','tsf','bgy'},
   expected_destinations={'bcn','mad'},
   expected_date='2026-11-14',
  )
  self.assertEqual(r_set.outcome,OUTCOME_VERIFIED_OFFERS)
  self.assertEqual(r_set.diagnostic.key,('BGY,TSF,VCE','BCN,MAD','2026-11-14',''))
  # Non-int carbon extras are coerced to None; blank airline strings are stripped.
  data=payload('flight-groups')
  data[2][0][0][0][1]=['Ryanair','  ','']
  data[2][0][0][0][22][7]=['unexpected']
  data[2][0][0][0][22][8]='bad'
  flights=parse_flights(html(data))
  fr=next(f for f in flights if f.price==338)
  self.assertEqual(fr.airlines,['Ryanair'])
  self.assertIsNone(fr.carbon.emission)
  self.assertIsNone(fr.carbon.typical_on_route)

if __name__=='__main__':unittest.main()
